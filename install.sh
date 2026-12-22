#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Installing Material Screensaver..."

mkdir -p ~/.local/bin \
         ~/.local/share/material-screensaver \
         ~/.local/share/icons/hicolor/48x48/apps \
         ~/.local/share/icons/hicolor/scalable/apps \
         ~/.config/systemd/user \
         ~/.local/share/applications

# Stage on the same filesystem as the destination so the final rename is atomic.
DATA_DIR="$HOME/.local/share/material-screensaver"
SCREENSAVERS_DIR="$DATA_DIR/screensavers"
TMP_DIR=""
BACKUP_DIR=""
cleanup_screensaver_stage() {
  local status=$?
  if [[ -n "${TMP_DIR:-}" && -d "$TMP_DIR" ]]; then
    rm -rf -- "$TMP_DIR"
  fi
  # If interrupted between moving the old directory aside and installing the
  # staged replacement, restore the last known-good version.
  if [[ -n "${BACKUP_DIR:-}" && -d "$BACKUP_DIR/previous" && ! -e "$SCREENSAVERS_DIR" ]]; then
    mv -- "$BACKUP_DIR/previous" "$SCREENSAVERS_DIR" || \
      echo "WARNING: failed to restore previous screensavers from $BACKUP_DIR/previous" >&2
  fi
  if [[ -n "${BACKUP_DIR:-}" && -d "$BACKUP_DIR" ]]; then
    rm -rf -- "$BACKUP_DIR"
  fi
  # The service was stopped before staging. If installation fails, restart it
  # against the restored/unchanged installation instead of leaving it stopped.
  if [[ "$status" -ne 0 && -d "$SCREENSAVERS_DIR" ]]; then
    systemctl --user start material-screensaver.service 2>/dev/null || \
      echo "WARNING: previous screensavers were preserved, but the service could not be restarted." >&2
  fi
  return "$status"
}
trap cleanup_screensaver_stage EXIT

# stop daemon briefly to avoid launching a half-written screensaver
systemctl --user stop material-screensaver.service 2>/dev/null || true

cp "$SCRIPT_DIR"/bin/*.py ~/.local/bin/
chmod +x ~/.local/bin/material-screensaver-ctl.py ~/.local/bin/material-screensaver-gui.py

TMP_DIR="$(mktemp -d "$DATA_DIR/.screensavers.new.XXXXXX")"
cp -a "$SCRIPT_DIR"/screensavers/. "$TMP_DIR"/
# Preserve the configured Matugen output across reinstalls; built-in fallback
# colors work if the target is missing.
MATUGEN_COLORS_PATH="$HOME/.config/matugen/matugen-colors.css"
if [[ -f "$HOME/.config/material-screensaver/config.json" ]]; then
  configured_path="$(python3 - "$HOME/.config/material-screensaver/config.json" <<'PY'
import json
import os
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        config = json.load(handle)
    value = config.get("matugen_colors_path", "") if isinstance(config, dict) else ""
    if isinstance(value, str) and value.strip():
        value = os.path.expanduser(value.strip())
        if os.path.isabs(value):
            print(os.path.normpath(value))
except (OSError, TypeError, ValueError):
    pass
PY
)"
  if [[ -n "$configured_path" ]]; then
    MATUGEN_COLORS_PATH="$configured_path"
  fi
fi
ln -sfn "$MATUGEN_COLORS_PATH" "$TMP_DIR/matugen-colors.css"
# only chmod regular files (ignore any future subdirs)
find "$TMP_DIR" -type f -exec chmod 644 {} + 2>/dev/null || true

if [[ -e "$SCREENSAVERS_DIR" ]]; then
  # Reserve a unique backup directory atomically; avoid mktemp -u, which has
  # a race between choosing the path and moving the existing installation.
  BACKUP_DIR="$(mktemp -d "$DATA_DIR/.screensavers.backup.XXXXXX")"
  mv -- "$SCREENSAVERS_DIR" "$BACKUP_DIR/previous"
fi
if ! mv -- "$TMP_DIR" "$SCREENSAVERS_DIR"; then
  echo "Failed to install screensavers; attempting to restore the previous version." >&2
  # The EXIT trap restores BACKUP_DIR/previous after this nonzero exit.
  exit 1
fi
TMP_DIR=""
if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
  rm -rf -- "$BACKUP_DIR"
  BACKUP_DIR=""
fi

# Proper hicolor icon placement (plus legacy fallback location)
cp "$SCRIPT_DIR"/icons/material-screensaver-icon.png \
   ~/.local/share/icons/hicolor/48x48/apps/material-screensaver.png
cp "$SCRIPT_DIR"/icons/material-screensaver-icon.svg \
   ~/.local/share/icons/hicolor/scalable/apps/material-screensaver.svg
cp "$SCRIPT_DIR"/icons/material-screensaver-icon.png \
   ~/.local/share/icons/material-screensaver.png

cp "$SCRIPT_DIR"/systemd/material-screensaver.service ~/.config/systemd/user/
cp "$SCRIPT_DIR"/applications/material-screensaver-settings.desktop ~/.local/share/applications/

# Companion GNOME Shell extension: blocks touchpad swipes with 3+ fingers while the
# screensaver's fullscreen viewer is focused. Self-guarded by window title, so
# normal desktop gestures are untouched. The shell must be restarted/re-logged
# once for a newly installed extension to be discovered; afterwards it loads.
EXT_UUID="material-screensaver-gestures@io.github.sakib"
EXT_BASE="$HOME/.local/share/gnome-shell/extensions"
mkdir -p "$EXT_BASE"
rm -rf -- "${EXT_BASE:?}/$EXT_UUID"
cp -a "$SCRIPT_DIR/extensions/$EXT_UUID" "$EXT_BASE/"
python3 - "$EXT_UUID" <<'PY'
import ast, subprocess, sys
uuid = sys.argv[1]
try:
    raw = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
                         capture_output=True, text=True).stdout.strip()
    enabled = ast.literal_eval(raw) if raw.startswith("[") else []
except Exception:
    enabled = []
if uuid not in enabled:
    enabled.append(uuid)
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions",
                    "[{}]".format(", ".join("'%s'" % x for x in enabled))], capture_output=True)
PY

systemctl --user daemon-reload || true
systemctl --user enable --now material-screensaver.service 2>/dev/null || \
  echo "Enable service failed (no user bus) — run systemctl --user enable --now material-screensaver.service after login" >&2
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -f ~/.local/share/icons/hicolor 2>/dev/null || true
gtk-update-icon-cache ~/.local/share/icons 2>/dev/null || true

echo "Done."
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  # Detach the GUI from the installer's stdio: otherwise a caller piping
  # install.sh output (e.g. `./install.sh | tail`) waits forever for EOF.
  ~/.local/bin/material-screensaver-gui.py </dev/null >/dev/null 2>&1 &
else
  echo "No DISPLAY — skipping GUI launch. Run material-screensaver-gui.py manually after login."
fi
