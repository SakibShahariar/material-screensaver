"""Direct coverage for the extracted session-lock module."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import support

import material_screensaver_session_lock as session_lock


class _Result:
    def __init__(self, returncode):
        self.returncode = returncode
        self.stderr = b""


def _glib_ok():
    try:
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib  # noqa: F401
        return True
    except Exception:
        return False


class TestCtlNamespace(unittest.TestCase):
    def test_reads_and_writes_through_to_backing_dict(self):
        backing = {"value": 1}
        ns = session_lock.CtlNamespace(backing)
        self.assertEqual(ns.value, 1)
        ns.value = 2
        ns.other = "x"
        self.assertEqual(backing, {"value": 2, "other": "x"})

    def test_missing_attribute_raises_attribute_error(self):
        ns = session_lock.CtlNamespace({})
        with self.assertRaises(AttributeError):
            ns.missing


class TestLockCommandChain(unittest.TestCase):
    def test_success_uses_namespace_command_list(self):
        events = []
        ns = SimpleNamespace(
            LOCK_COMMANDS=[["first-lock"], ["second-lock"]],
            _log_event=lambda event, **fields: events.append((event, fields)),
        )
        with mock.patch.object(session_lock.subprocess, "run", return_value=_Result(0)) as run:
            self.assertTrue(session_lock.lock_screen(ns))
        run.assert_called_once_with(["first-lock"], capture_output=True, timeout=3)
        self.assertEqual(events, [("session_lock_succeeded", {"backend": "first-lock"})])

    def test_failure_falls_through_to_next_candidate(self):
        events = []
        ns = SimpleNamespace(
            LOCK_COMMANDS=[["first-lock"], ["second-lock"]],
            _log_event=lambda event, **fields: events.append((event, fields)),
        )
        with mock.patch.object(
            session_lock.subprocess, "run",
            side_effect=[_Result(1), _Result(0)],
        ):
            self.assertTrue(session_lock.lock_screen(ns))
        self.assertEqual(
            [event for event, _ in events],
            ["session_lock_backend_failed", "session_lock_succeeded"],
        )

    def test_all_candidates_failing_returns_false(self):
        events = []
        ns = SimpleNamespace(
            LOCK_COMMANDS=[["only-lock"]],
            _log_event=lambda event, **fields: events.append(event),
        )
        with mock.patch.object(session_lock.subprocess, "run", return_value=_Result(2)):
            self.assertFalse(session_lock.lock_screen(ns))
        self.assertEqual(events, ["session_lock_backend_failed", "session_lock_failed"])


class TestScreenSaverSignal(unittest.TestCase):
    def _namespace(self, active):
        calls = {"hidden": 0, "rearmed": 0, "hooks": []}
        ns = SimpleNamespace(
            _session_locked=False,
            _is_showing=False,
            _log_event=lambda *a, **k: None,
            _dbg=lambda *a, **k: None,
            _run_user_hook=calls["hooks"].append,
            is_viewer_active=lambda: active,
            hide_viewer=lambda: calls.__setitem__("hidden", calls["hidden"] + 1),
            _daemon_switch_to_idle_watch=lambda: calls.__setitem__("rearmed", calls["rearmed"] + 1),
        )
        return ns, calls

    def test_lock_hides_viewer_and_runs_lock_hook(self):
        ns, calls = self._namespace(active=True)
        session_lock.on_screen_saver_active_changed(ns, True)
        self.assertTrue(ns._session_locked)
        self.assertEqual(calls["hidden"], 1)
        self.assertEqual(calls["hooks"], ["lock"])
        self.assertEqual(calls["rearmed"], 0)

    def test_unlock_rearms_idle_watch_and_runs_unlock_hook(self):
        ns, calls = self._namespace(active=False)
        ns._session_locked = True
        session_lock.on_screen_saver_active_changed(ns, False)
        self.assertFalse(ns._session_locked)
        self.assertEqual(calls["hooks"], ["unlock"])
        self.assertEqual(calls["rearmed"], 1)

    def test_repeated_state_does_not_repeat_hook(self):
        ns, calls = self._namespace(active=True)
        session_lock.on_screen_saver_active_changed(ns, True)
        session_lock.on_screen_saver_active_changed(ns, True)
        self.assertEqual(calls["hooks"], ["lock"])


@unittest.skipUnless(_glib_ok(), "GI/GLib unavailable")
class TestLockTimer(unittest.TestCase):
    def setUp(self):
        from gi.repository import GLib
        self.GLib = GLib
        self.calls = []
        self.ns = SimpleNamespace(
            _lock_timeout_id=None,
            load_config=lambda: {"lock_after_seconds": 1},
            _log_event=lambda *a, **k: None,
            _dbg=lambda *a, **k: None,
            _is_showing=True,
            is_viewer_active=lambda: True,
            hide_viewer=lambda: self.calls.append("hide"),
            _lock_screen_async=lambda callback: (self.calls.append("lock"), callback(True)),
        )

    def tearDown(self):
        session_lock.cancel_lock(self.ns)
        self.ns._lock_timeout_id = None

    def _run_for(self, ms):
        loop = self.GLib.MainLoop()
        self.GLib.timeout_add(ms, loop.quit)
        loop.run()

    def _run_until(self, predicate, timeout_ms=10000):
        """Run the loop until predicate() is true (or the timeout elapses)."""
        loop = self.GLib.MainLoop()

        def check():
            if predicate():
                loop.quit()
                return False
            return True

        self.GLib.timeout_add(50, check)
        self.GLib.timeout_add(timeout_ms, loop.quit)
        loop.run()

    def test_schedules_timeout_and_locks_before_hiding(self):
        session_lock.schedule_lock(self.ns)
        self.assertIsNotNone(self.ns._lock_timeout_id)
        self._run_until(lambda: "hide" in self.calls)
        self.assertEqual(self.calls, ["lock", "hide"])

    def test_cancel_removes_pending_timeout(self):
        session_lock.schedule_lock(self.ns)
        session_lock.cancel_lock(self.ns)
        self.assertIsNone(self.ns._lock_timeout_id)
        # Longer than the 1 s lock delay: the removed source must never fire.
        self._run_for(2500)
        self.assertEqual(self.calls, [])

    def test_zero_disables_timer(self):
        self.ns.load_config = lambda: {"lock_after_seconds": 0}
        session_lock.schedule_lock(self.ns)
        self.assertIsNone(self.ns._lock_timeout_id)


class TestControlScriptWiring(unittest.TestCase):
    def test_ctl_keeps_thin_wrappers_and_namespace(self):
        source = (Path(support.REPO_ROOT) / "bin" / "material-screensaver-ctl.py").read_text(
            encoding="utf-8")
        self.assertIn("import material_screensaver_session_lock as session_lock", source)
        self.assertIn("_CTL_NS = session_lock.CtlNamespace(globals())", source)
        self.assertIn("def _schedule_lock():\n    return session_lock.schedule_lock(_CTL_NS)", source)
        self.assertNotIn("def _lock_screen():\n    \"\"\"Try supported session-lock commands", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
