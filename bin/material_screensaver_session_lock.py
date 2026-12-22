"""Session-lock and lock-timer logic for Material Screensaver.

Extracted from ``material-screensaver-ctl.py`` (see issue #35). The functions
here operate on a namespace object supplied by the caller instead of importing
``ctl`` (which would be circular): every dependency is looked up on ``ns`` at
call time. ``ctl.py`` passes a proxy over its own module globals, so monkey
patching ``ctl.<name>`` from tests keeps working exactly as before.
"""
import subprocess
import sys
import time


class CtlNamespace:
    """Attribute proxy over the calling ctl module's globals.

    ctl.py is loaded both as a script and through importlib without being
    registered in ``sys.modules``, so the functions here cannot import it by
    name. Proxying its ``globals()`` dict preserves live attribute lookups:
    reads see current values and writes land back in ctl's module globals.
    """

    def __init__(self, namespace):
        object.__setattr__(self, "_namespace", namespace)

    def __getattr__(self, name):
        try:
            return self._namespace[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        self._namespace[name] = value


# Locks the session once the screensaver has been visible for lock_after_seconds.
# Ordered by preference; each candidate must report success (rc==0) or the next
# one is tried. A failing call (rc!=0, e.g. org.gnome.ScreenSaver absent on
# modern GNOME) falls through instead of silently stopping the chain.
LOCK_COMMANDS = [
    ["gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
     "--object-path", "/org/gnome/ScreenSaver",
     "--method", "org.gnome.ScreenSaver.Lock"],
    ["loginctl", "lock-session"],
    ["xdg-screensaver", "lock"],
]


def lock_screen(ns):
    """Try supported session-lock commands; return True only when one succeeds."""
    for cmd in ns.LOCK_COMMANDS:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=3)
        except Exception as exc:
            print(f"Session lock command failed ({cmd[0]}): {exc}", file=sys.stderr)
            continue  # binary missing or timed out -> try the next candidate
        if r.returncode == 0:
            ns._log_event("session_lock_succeeded", backend=cmd[0])
            return True
        ns._log_event("session_lock_backend_failed", backend=cmd[0], status=r.returncode)
        detail = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        print(
            f"Session lock command failed ({cmd[0]}, exit {r.returncode}){suffix}",
            file=sys.stderr,
        )
    ns._log_event("session_lock_failed")
    print("Unable to lock the session: all lock commands failed; keeping screensaver visible.", file=sys.stderr)
    return False


def lock_screen_async(ns, on_complete):
    """Try lock commands without blocking GLib's main loop.

    The callback receives True only after a command exits successfully. Failed
    candidates fall through in order, just like lock_screen().
    """
    try:
        import threading
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib
    except Exception as exc:
        print(f"Cannot use asynchronous session locking: {exc}", file=sys.stderr)
        on_complete(False)
        return

    def lock_in_background():
        try:
            locked = ns._lock_screen()
        except Exception as exc:
            print(f"Session lock worker failed: {exc}", file=sys.stderr)
            locked = False
        try:
            GLib.idle_add(on_complete, locked, priority=GLib.PRIORITY_DEFAULT)
        except Exception as exc:
            print(f"Could not return session lock result to GTK: {exc}", file=sys.stderr)

    try:
        threading.Thread(target=lock_in_background, name="material-screensaver-lock", daemon=True).start()
    except Exception as exc:
        print(f"Could not start session lock worker: {exc}", file=sys.stderr)
        on_complete(False)


def on_screen_saver_active_changed(ns, active):
    """Track GNOME lock state and keep idle callbacks from reopening the viewer."""
    was_locked = ns._session_locked
    ns._session_locked = bool(active)
    if was_locked != ns._session_locked:
        ns._log_event("session_lock_detected" if ns._session_locked else "session_unlocked")
        ns._run_user_hook("lock" if ns._session_locked else "unlock")
    if ns._session_locked:
        ns._dbg("session lock detected; hiding viewer and suspending idle watch")
        if ns.is_viewer_active() or ns._is_showing:
            try:
                ns.hide_viewer()
            except Exception as exc:
                print(f"Failed to hide viewer on session lock: {exc}", file=sys.stderr)
        return
    ns._dbg("session unlocked; re-arming idle watch")
    try:
        ns._daemon_switch_to_idle_watch()
    except Exception as exc:
        print(f"Failed to re-arm idle watch after unlock: {exc}", file=sys.stderr)


def monitor_login1_session_lock(ns):
    """Use logind LockedHint as a fallback to GNOME's optional ScreenSaver signal."""
    import os
    try:
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        manager = Gio.DBusProxy.new_sync(
            bus, Gio.DBusProxyFlags.NONE, None,
            "org.freedesktop.login1", "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager", None,
        )
        session_id = os.environ.get("XDG_SESSION_ID")
        if session_id:
            result = manager.call_sync(
                "GetSession", GLib.Variant("(s)", (session_id,)),
                Gio.DBusCallFlags.NONE, 2000, None,
            )
            (session_path,) = result.unpack()
        else:
            try:
                # A user service is normally a child of the per-user manager,
                # not of the graphical session.  Consequently GetSessionByPID
                # cannot resolve the service PID on systems with separate
                # session and manager scopes.
                result = manager.call_sync(
                    "GetSessionByPID", GLib.Variant("(u)", (os.getpid(),)),
                    Gio.DBusCallFlags.NONE, 2000, None,
                )
                (session_path,) = result.unpack()
            except Exception:
                result = manager.call_sync(
                    "ListSessions", None, Gio.DBusCallFlags.NONE, 2000, None,
                )
                sessions = result.unpack()[0]
                session_path = None
                for candidate_id, uid, _user, seat, candidate_path in sessions:
                    if uid != os.getuid() or not seat:
                        continue
                    candidate = Gio.DBusProxy.new_sync(
                        bus, Gio.DBusProxyFlags.NONE, None,
                        "org.freedesktop.login1", candidate_path,
                        "org.freedesktop.login1.Session", None,
                    )
                    active = candidate.get_cached_property("Active")
                    if active is None or active.get_boolean():
                        session_path = candidate_path
                        break
                if session_path is None:
                    raise RuntimeError("no active graphical session found")
        proxy = Gio.DBusProxy.new_sync(
            bus, Gio.DBusProxyFlags.NONE, None,
            "org.freedesktop.login1", session_path,
            "org.freedesktop.login1.Session", None,
        )
        ns._login1_session_proxy = proxy

        def on_properties_changed(_proxy, changed, _invalidated):
            value = changed.lookup_value("LockedHint", None)
            if value is not None:
                try:
                    ns._on_screen_saver_active_changed(value.get_boolean())
                except Exception as exc:
                    print(f"Failed to process logind lock state: {exc}", file=sys.stderr)

        proxy.connect("g-properties-changed", on_properties_changed)
        locked = proxy.get_cached_property("LockedHint")
        if locked is not None:
            # This is an initial snapshot, not a transition; do not run hooks
            # merely because the daemon started while the session was locked.
            ns._session_locked = locked.get_boolean()
            if not ns._session_locked:
                try:
                    ns._daemon_switch_to_idle_watch()
                except Exception as exc:
                    print(f"Failed to arm idle watch from initial logind state: {exc}", file=sys.stderr)
        ns._log_event("lock_monitor_subscribed", backend="systemd-logind")
        return True
    except Exception as exc:
        ns._log_event("lock_monitor_failed", backend="systemd-logind", error=type(exc).__name__)
        print(f"Unable to monitor session lock state via systemd-logind: {exc}", file=sys.stderr)
        return False


def schedule_lock(ns):
    try:
        if ns._lock_timeout_id is not None:
            try:
                from gi.repository import GLib
                GLib.source_remove(ns._lock_timeout_id)
            except Exception as exc:
                ns._dbg(f"Suppressed non-fatal exception in _schedule_lock: {exc}")
            ns._lock_timeout_id = None
        cfg = ns.load_config()
        secs = int(cfg.get("lock_after_seconds", 300) or 0)
        if secs <= 0:
            return
        # Don't gate on is_viewer_active here — windows are only present()'d and fullscreen deferred to idle,
        # so get_visible may still be false and lock would never schedule on first Show
        from gi.repository import GLib
        def _do_lock():
            ns._lock_timeout_id = None
            ns._log_event("lock_timer_fired")
            # The viewer can briefly report inactive while its Wayland window
            # is transitioning even though this daemon still owns the active
            # screensaver session. Do not silently skip the configured lock.
            if ns._is_showing or ns.is_viewer_active():
                ns._log_event("session_lock_attempted")
                # Never dismiss the screensaver unless a lock command reports success.
                # Async execution keeps the GTK/GLib main loop responsive.
                def on_locked(locked):
                    if locked:
                        try:
                            ns.hide_viewer()
                        except Exception as exc:
                            print(f"Failed to hide viewer after session lock: {exc}",
                                  file=sys.stderr)
                ns._lock_screen_async(on_locked)
            return False
        ns._lock_timeout_id = GLib.timeout_add_seconds(secs, _do_lock)
    except Exception as exc:
        ns._dbg(f"Suppressed non-fatal exception in _schedule_lock: {exc}")


def handle_user_active_watch(ns, add_idle_watch):
    """Handle Mutter's user-active watch firing.

    While the viewer is showing, its own focus grabs and fullscreen transitions
    keep this watch firing. Cancelling the lock there meant it never fired
    during an active screensaver, so restart the delay instead. When no viewer
    is showing, activity cancels the pending lock and re-arms normal idle.
    """
    if ns._is_showing or ns.is_viewer_active():
        # lock_after_seconds is a deadline from viewer start: activity must not
        # push it back, or a screensaver with any input never locks at all.
        ns._log_event("lock_deadline_kept", reason="viewer_active")
    else:
        ns._cancel_lock()
        add_idle_watch()


def reset_lock_timer_from_activity(ns):
    """Restart the configured lock delay after user activity.

    Ignored while the viewer is showing: lock_after_seconds is a fixed deadline
    from activation, so viewer input cannot postpone the lock indefinitely.
    """
    if ns._is_showing or ns.is_viewer_active():
        ns._log_event("lock_deadline_kept", reason="viewer_activity")
        return
    ns._schedule_lock()


def notify_lock_activity(ns):
    """Reset the daemon lock timer at most once per second during input activity."""
    now = time.monotonic()
    if (
        ns._activity_reset_last is not None
        and now - ns._activity_reset_last < ns._ACTIVITY_RESET_INTERVAL
    ):
        return False
    ns._activity_reset_last = now
    if ns._is_viewer_mode:
        ok, error = ns._call_daemon("Activity")
        if not ok:
            ns._dbg(f"Could not reset daemon lock timer after activity: {error}")
    else:
        ns._reset_lock_timer_from_activity()
    return True


def cancel_countdown_sources(ns, label, sources, source_remove):
    """Cancel pending countdown callbacks and hide the warning label."""
    if sources.get("cancelled"):
        return
    sources["cancelled"] = True
    for key in ("delay", "tick"):
        source_id = sources.get(key)
        if source_id is not None:
            try:
                source_remove(source_id)
            except Exception as exc:
                ns._dbg(f"Suppressed non-fatal exception cancelling countdown: {exc}")
            sources[key] = None
    label.set_visible(False)


def cancel_lock(ns):
    try:
        if ns._lock_timeout_id is not None:
            from gi.repository import GLib
            try:
                GLib.source_remove(ns._lock_timeout_id)
            except Exception as exc:
                ns._dbg(f"Suppressed non-fatal exception in _cancel_lock: {exc}")
            ns._lock_timeout_id = None
    except Exception as exc:
        ns._dbg(f"Suppressed non-fatal exception in _cancel_lock: {exc}")
