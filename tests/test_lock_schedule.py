"""Logic tests for lock scheduling (_schedule_lock / _cancel_lock).

Running a real GLib main loop with mocked side-effects exercises the actual
timeout bookkeeping: scheduling, zero/negative disable, cancel, reschedule
dedup, and the viewer-active guard — all without a GNOME session.
Skipped when GI/GLib is unavailable.
"""
import unittest
from unittest import mock
import warnings

import support

warnings.filterwarnings("ignore", category=DeprecationWarning,
                        module="gi.events")


def _glib_ok():
    try:
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib  # noqa: F401
        return True
    except Exception:
        return False


@unittest.skipUnless(_glib_ok(), "GI/GLib unavailable; lock-schedule logic tests skipped")
class TestScheduleLock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = support.load_ctl()
        from gi.repository import GLib
        cls.GLib = GLib

        cls._orig = {
            "lock_screen_async": cls.ctl._lock_screen_async,
            "hide_viewer": cls.ctl.hide_viewer,
            "is_viewer_active": cls.ctl.is_viewer_active,
            "load_config": cls.ctl.load_config,
        }

    def setUp(self):
        import tempfile
        self.calls = []
        self.viewer_active = True
        self.cfg = {"active": "blob.html", "idle_seconds": 300,
                    "lock_after_seconds": 1, "clock_format": "24h",
                    "random": False}
        def fake_lock_async(callback):
            self.calls.append("lock")
            callback(True)  # the scheduler hides only after a confirmed lock
        self.ctl._lock_screen_async = fake_lock_async
        self.ctl.hide_viewer = lambda: self.calls.append("hide")
        self.ctl.is_viewer_active = lambda: self.viewer_active
        self.ctl.load_config = lambda: self.cfg
        self.ctl._lock_timeout_id = None
        self.ctl._cancel_lock()

    def tearDown(self):
        self.ctl._cancel_lock()
        self.ctl._lock_timeout_id = None
        for name, fn in self._orig.items():
            setattr(self.ctl, name, fn)

    def run_for(self, ms):
        """Run the main loop until `ms` milliseconds have passed."""
        loop = self.GLib.MainLoop()
        self.GLib.timeout_add(ms, loop.quit)
        loop.run()

    def test_lock_fires_then_hides_after_timeout(self):
        self.ctl._schedule_lock()
        self.assertIsNotNone(self.ctl._lock_timeout_id, "expected a scheduled timeout")
        self.run_for(2500)
        self.assertIn("lock", self.calls, "_lock_screen_async not called after lock_after_seconds")
        self.assertIn("hide", self.calls, "viewer not hidden after locking")
        self.assertLess(self.calls.index("lock"), self.calls.index("hide"),
                        "must lock before hiding the viewer")

    def test_failed_lock_keeps_viewer_visible(self):
        def failed_lock_async(callback):
            self.calls.append("lock")
            callback(False)
        self.ctl._lock_screen_async = failed_lock_async
        self.ctl._schedule_lock()
        self.run_for(2500)
        self.assertIn("lock", self.calls, "lock command was not attempted")
        self.assertNotIn("hide", self.calls, "viewer must remain visible when locking fails")

    def test_zero_disables_lock(self):
        self.cfg["lock_after_seconds"] = 0
        self.ctl._schedule_lock()
        self.assertIsNone(self.ctl._lock_timeout_id, "0 should schedule nothing")
        self.run_for(1500)
        self.assertEqual(self.calls, [], "lock fired despite lock_after_seconds=0")

    def test_negative_disables_lock(self):
        self.cfg["lock_after_seconds"] = -5
        self.ctl._schedule_lock()
        self.assertIsNone(self.ctl._lock_timeout_id)
        self.run_for(1500)
        self.assertEqual(self.calls, [])

    def test_cancel_prevents_lock(self):
        self.ctl._schedule_lock()
        self.ctl._cancel_lock()
        self.assertIsNone(self.ctl._lock_timeout_id)
        self.run_for(2000)
        self.assertEqual(self.calls, [], "lock fired after cancel")

    def test_reschedule_does_not_double_fire(self):
        # Second schedule must remove the first timeout (dedup).
        self.cfg["lock_after_seconds"] = 60
        self.ctl._schedule_lock()
        self.cfg["lock_after_seconds"] = 1
        self.ctl._schedule_lock()
        self.run_for(2500)
        self.assertEqual(self.calls.count("lock"), 1, "lock fired more than once")

    def test_lock_skipped_when_viewer_inactive(self):
        self.viewer_active = False
        self.ctl._schedule_lock()
        self.run_for(2000)
        self.assertEqual(self.calls, [], "locked/hid even though viewer was not active")



class TestCountdownCancellation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = support.load_ctl()

    class Label:
        def __init__(self):
            self.visible = True

        def set_visible(self, visible):
            self.visible = visible

    def test_cancels_both_delayed_start_and_repeating_tick(self):
        label = self.Label()
        sources = {"delay": 11, "tick": 12, "cancelled": False}
        removed = []
        self.ctl._cancel_countdown_sources(label, sources, removed.append)
        self.assertEqual(removed, [11, 12])
        self.assertEqual(sources, {"delay": None, "tick": None, "cancelled": True})
        self.assertFalse(label.visible)

    def test_cancellation_is_idempotent(self):
        label = self.Label()
        sources = {"delay": 21, "tick": 22, "cancelled": False}
        removed = []
        self.ctl._cancel_countdown_sources(label, sources, removed.append)
        self.ctl._cancel_countdown_sources(label, sources, removed.append)
        self.assertEqual(removed, [21, 22])

    def test_source_removal_failure_still_hides_and_clears_timer(self):
        label = self.Label()
        sources = {"delay": 31, "tick": 32, "cancelled": False}

        def fail(_source_id):
            raise RuntimeError("source already finished")

        self.ctl._cancel_countdown_sources(label, sources, fail)
        self.assertEqual(sources, {"delay": None, "tick": None, "cancelled": True})
        self.assertFalse(label.visible)



    def test_viewer_input_does_not_restart_lock_deadline(self):
        import pathlib
        bin_dir = pathlib.Path(support.REPO_ROOT) / "bin"
        source = (
            (bin_dir / "material-screensaver-ctl.py").read_text(encoding="utf-8")
            + (bin_dir / "material_screensaver_session_lock.py").read_text(encoding="utf-8")
        )
        self.assertNotIn("def restart_countdown(", source)
        self.assertEqual(source.count("_notify_lock_activity()"), 4)  # 3 handlers + def
        self.assertNotIn("restart_countdown()", source)
        self.assertIn("lock_deadline_kept", source)

    def test_status_pills_use_accent_colors_without_osd_class(self):
        import pathlib
        source = (pathlib.Path(support.REPO_ROOT) / "bin" / "material-screensaver-ctl.py").read_text(
            encoding="utf-8")
        block = source[source.index("viewer_content = Gtk.Overlay()"):
                       source.index("viewer_content.add_overlay(countdown)")]
        self.assertNotIn('add_css_class("osd")', block)
        self.assertIn("label.material-accent-pill {", block)
        self.assertIn("color: @accent_fg_color;", block)
        self.assertIn("background-color: @accent_bg_color;", block)
        self.assertIn('indicator.add_css_class("material-accent-pill")', block)
        self.assertIn('countdown.add_css_class("material-accent-pill")', block)


class TestActivityLockReset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = support.load_ctl()

    def setUp(self):
        self.original_mode = self.ctl._is_viewer_mode
        self.original_last = self.ctl._activity_reset_last
        self.ctl._activity_reset_last = None

    def tearDown(self):
        self.ctl._is_viewer_mode = self.original_mode
        self.ctl._activity_reset_last = self.original_last

    def test_viewer_activity_resets_daemon_timer_at_most_once_per_second(self):
        calls = []
        self.ctl._is_viewer_mode = True
        with mock.patch.object(
            self.ctl.time, "monotonic", side_effect=[10.0, 10.1, 10.25]
        ), mock.patch.object(
            self.ctl, "_call_daemon", side_effect=lambda method: (calls.append(method) or True, None)
        ):
            self.assertTrue(self.ctl._notify_lock_activity())
            self.assertFalse(self.ctl._notify_lock_activity())
            self.assertTrue(self.ctl._notify_lock_activity())
        self.assertEqual(calls, ["Activity", "Activity"])

    def test_standalone_activity_resets_local_timer(self):
        self.ctl._is_viewer_mode = False
        with mock.patch.object(self.ctl.time, "monotonic", return_value=20.0), \
             mock.patch.object(self.ctl, "_schedule_lock") as schedule:
            self.assertTrue(self.ctl._notify_lock_activity())
        schedule.assert_called_once_with()

    def test_daemon_activity_handler_reschedules_lock_timer_when_idle(self):
        self.ctl._is_showing = False
        with mock.patch.object(self.ctl, "_schedule_lock") as schedule, \
             mock.patch.object(self.ctl, "is_viewer_active", lambda: False):
            self.ctl._reset_lock_timer_from_activity()
        schedule.assert_called_once_with()

    def test_daemon_activity_handler_keeps_deadline_while_viewer_active(self):
        self.ctl._is_showing = True
        with mock.patch.object(self.ctl, "_schedule_lock") as schedule:
            self.ctl._reset_lock_timer_from_activity()
        schedule.assert_not_called()

    def test_dbus_interface_exposes_activity_method_and_input_handlers_use_it(self):
        from pathlib import Path
        source = (Path(support.REPO_ROOT) / "bin" / "material-screensaver-ctl.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('<method name="Activity"/>', source)
        self.assertIn('elif method == "Activity":\n                                _reset_lock_timer_from_activity()', source)
        self.assertGreaterEqual(source.count("_notify_lock_activity()"), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)