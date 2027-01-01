"""Unit suite: the relayout helpers a stop request can end early, and the
coverage check that guards the swap (§12d).

No media, no mpv, no windows: the window lookup and the z-order calls are
stubbed, so the cancellation semantics are checked directly - a stop request
must not be held behind WINDOW_TIMEOUT per tile or behind the raise retries.
The coverage decision is checked against a scripted z-order walk: a run-mate
window (a retiring old tile) blocks a replacement only where it overlaps it.
The end-to-end handoff (stop during relayout -> both batches to the normal
shutdown) and the real-desktop convergence of the raise are proven by
functional.test_exit_key's space_stop case.
"""
import ctypes
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.media import Rect

import src.mode_run as run_mode

# The Win32-facing helpers the relayout paths call; stubbed per test, restored
# after, so no case depends on the desktop it runs on.
PATCHED = ("find_window_by_pid", "set_window_zorder", "_tile_is_covered")


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


class FakeRegistry:
    """The raise loop only reaches the registry through _tile_is_covered."""

    def pids(self):
        return set()


class _CtypesShim:
    """ctypes with byref() replaced by identity.

    The real Win32 out-parameters are CArgObjects a Python fake cannot write
    through; handing the caller's own object back lets the scripted desktop
    fill pids and rectangles the way the real calls do.
    """

    def __getattr__(self, name):
        return getattr(ctypes, name)

    byref = staticmethod(lambda obj: obj)


class ScriptedDesktop:
    """A fake _user32: a scripted z-order (top first) and window rectangles."""

    def __init__(self, windows):
        # windows: (hwnd, pid, (left, top, right, bottom)), z-order top first.
        self.order = windows
        self.pids = {hwnd: pid for hwnd, pid, _ in windows}
        self.rects = {hwnd: rect for hwnd, _, rect in windows}

    def EnumWindows(self, callback, lparam):
        for hwnd, _pid, _rect in self.order:
            if not callback(hwnd, lparam):
                break
        return True

    def IsWindowVisible(self, hwnd):
        return True

    def GetParent(self, hwnd):
        return 0

    def GetWindowThreadProcessId(self, hwnd, owner):
        owner.value = self.pids[hwnd]
        return 1

    def GetWindowRect(self, hwnd, rect):
        rect.left, rect.top, rect.right, rect.bottom = self.rects[hwnd]
        return True

    def GetWindowTextLengthW(self, hwnd):
        return 0

    def GetWindowTextW(self, hwnd, buf, size):
        return 0


class FakeTileRegistry:
    def __init__(self, pids):
        self._pids = pids

    def pids(self):
        return self._pids


class TestTileIsCovered(unittest.TestCase):
    """A run-mate window hides the replacement only where it overlaps it.

    During a relayout the old tiles are still up while the replacements are
    raised. An overlapping old-tile window above a replacement really hides
    it, so it must count as a blocker - otherwise the swap commits and retires
    the old layout on top of a replacement that never reached the front.
    """

    PATCHED = ("ctypes", "_user32", "_GetWindowLongPtrW")

    def setUp(self):
        self._saved = {name: getattr(run_mode, name) for name in self.PATCHED}

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(run_mode, name, value)

    def covered_with(self, windows, pid):
        run_mode.ctypes = _CtypesShim()
        run_mode._user32 = ScriptedDesktop(windows)
        run_mode._GetWindowLongPtrW = lambda hwnd, index: 0
        registry = FakeTileRegistry({p for _, p, _ in windows})
        return run_mode._tile_is_covered(pid, registry)

    def test_an_overlapping_old_tile_above_blocks(self):
        # The replacement (pid 9) sits below a retiring old tile (pid 7)
        # whose rectangle overlaps it: the swap must not commit.
        self.assertTrue(self.covered_with(
            [(10, 7, (0, 0, 50, 50)),
             (20, 9, (0, 0, 100, 100))], 9))

    def test_a_containing_old_tile_above_blocks(self):
        self.assertTrue(self.covered_with(
            [(10, 7, (0, 0, 200, 200)),
             (20, 9, (0, 0, 100, 100))], 9))

    def test_a_non_overlapping_old_tile_above_does_not_block(self):
        # The old tile is above in the z-order but elsewhere on screen:
        # the replacement is visible.
        self.assertFalse(self.covered_with(
            [(10, 7, (500, 500, 600, 600)),
             (20, 9, (0, 0, 100, 100))], 9))

    def test_an_old_tile_touching_an_edge_does_not_block(self):
        # Adjacent tiles share an edge, not area.
        self.assertFalse(self.covered_with(
            [(10, 7, (100, 0, 200, 100)),
             (20, 9, (0, 0, 100, 100))], 9))

    def test_an_old_tile_below_does_not_block(self):
        self.assertFalse(self.covered_with(
            [(20, 9, (0, 0, 100, 100)),
             (10, 7, (0, 0, 50, 50))], 9))

    def test_a_foreign_window_above_blocks(self):
        self.assertTrue(self.covered_with(
            [(30, 1234, (0, 0, 10, 10)),
             (20, 9, (0, 0, 100, 100))], 9))

    def test_a_missing_target_is_covered(self):
        # A window that vanished mid-check cannot be verified on screen.
        self.assertTrue(self.covered_with([(10, 7, (0, 0, 50, 50))], 9))


class CancelTest(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(run_mode, name) for name in PATCHED}

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(run_mode, name, value)

    def stub_no_window(self):
        """No window ever appears, and every existing window stays covered."""
        run_mode.find_window_by_pid = lambda pid: None
        run_mode.set_window_zorder = lambda hwnd, to_front: True
        run_mode._tile_is_covered = lambda pid, registry: True


class TestWaitForWindow(CancelTest):
    def test_a_cancelled_wait_returns_none_without_waiting_out_the_timeout(self):
        calls = []

        def find(pid):
            calls.append(pid)
            return None

        run_mode.find_window_by_pid = find
        started = time.monotonic()
        result = run_mode.wait_for_window(4242, 30.0, cancel=lambda: len(calls) >= 2)
        elapsed = time.monotonic() - started
        self.assertIsNone(result, "a cancelled wait must not return a window")
        self.assertLess(elapsed, 1.0,
                        "the cancelled wait ran towards the full 30 s timeout")

    def test_cancel_wins_over_a_window_that_is_already_there(self):
        # A stop request ends the relayout at any stage, window or not.
        run_mode.find_window_by_pid = lambda pid: 0x1234
        self.assertIsNone(run_mode.wait_for_window(1, 5.0, cancel=lambda: True))

    def test_a_window_that_is_there_is_returned(self):
        run_mode.find_window_by_pid = lambda pid: 0x1234
        self.assertEqual(run_mode.wait_for_window(1, 5.0), 0x1234)

    def test_without_cancel_the_wait_still_times_out(self):
        self.stub_no_window()
        started = time.monotonic()
        result = run_mode.wait_for_window(1, 0.2)
        elapsed = time.monotonic() - started
        self.assertIsNone(result)
        self.assertGreaterEqual(elapsed, 0.15,
                                "the wait did not honour its timeout")


class TestRaiseNewTiles(CancelTest):
    def test_a_cancelled_raise_touches_no_window(self):
        # The stop flag is polled before any Win32 call: a cancelled raise
        # must not reach the z-order or the coverage enumeration at all.
        def boom(*args, **kwargs):
            raise AssertionError("a cancelled raise still ran a Win32 helper")

        run_mode.find_window_by_pid = boom
        run_mode.set_window_zorder = boom
        run_mode._tile_is_covered = boom
        self.assertFalse(run_mode._raise_new_tiles([{"proc": FakeProc(1)}],
                                                   FakeRegistry(),
                                                   cancel=lambda: True))

    def test_a_cancelled_raise_ends_early_instead_of_running_all_attempts(self):
        # RELAYOUT_RAISE_ATTEMPTS * RELAYOUT_RAISE_SETTLE is ~4 s; cancelling
        # after two attempts must end it in a fraction of that.
        self.stub_no_window()
        attempts = {"n": 0}

        def cancel():
            attempts["n"] += 1
            return attempts["n"] > 2

        started = time.monotonic()
        result = run_mode._raise_new_tiles([{"proc": FakeProc(1)}],
                                           FakeRegistry(), cancel=cancel)
        elapsed = time.monotonic() - started
        self.assertFalse(result)
        self.assertLess(elapsed, 1.0,
                        "the cancelled raise ran towards all 40 attempts")


class TestMoveWindow(unittest.TestCase):
    """The reveal half of the relayout staging (§12d): a replacement window
    comes up at the staging corner, and once every window is up and parked
    _move_window puts it on its rect - without touching the z-order park or
    the user's foreground."""

    def _move_with(self, result):
        calls = []

        class FakeUser32:
            def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
                calls.append((hwnd, x, y, w, h, flags))
                return result

        original = run_mode._user32
        run_mode._user32 = FakeUser32()
        try:
            ok = run_mode._move_window(4242, Rect(100, 200, 320, 240))
        finally:
            run_mode._user32 = original
        return ok, calls

    def test_a_move_lands_the_window_on_its_rect_keeping_z_and_focus(self):
        ok, calls = self._move_with(1)
        self.assertTrue(ok)
        self.assertEqual(calls, [(4242, 100, 200, 320, 240,
                                  run_mode.SWP_NOZORDER | run_mode.SWP_NOACTIVATE)])

    def test_a_failed_move_is_reported(self):
        ok, _calls = self._move_with(0)
        self.assertFalse(ok)


class TestSinkConsole(unittest.TestCase):
    """The relayout race (§12d): closing an old tile promotes the next
    window in the z-order, and activation raises it to the top of the
    normal band - if the console is next in line it covers the new
    tiles, so `_sink_console` drops it to the bottom."""

    def _patch(self, console, parents, sink_result=True):
        """Stub kernel32/user32: `console` is GetConsoleWindow's return,
        `parents` maps hwnd -> parent; returns the SetWindowPos calls."""
        calls = []

        class FakeKernel32:
            def GetConsoleWindow(self):
                return console

        class FakeUser32:
            def GetParent(self, hwnd):
                return parents.get(hwnd, 0)

            def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
                calls.append((hwnd, after, x, y, w, h, flags))
                return sink_result

        originals = (run_mode._kernel32, run_mode._user32)
        run_mode._kernel32, run_mode._user32 = FakeKernel32(), FakeUser32()
        return originals, calls

    def test_sinks_the_top_level_window(self):
        # Windows Terminal: GetConsoleWindow is the PseudoConsoleWindow
        # child (hwnd 10), its parent the visible hosting window (20).
        originals, calls = self._patch(10, {10: 20, 20: 0})
        try:
            self.assertTrue(run_mode._sink_console())
        finally:
            run_mode._kernel32, run_mode._user32 = originals
        self.assertEqual(calls, [(20, run_mode.HWND_BOTTOM, 0, 0, 0, 0,
                                  run_mode.SWP_NOMOVE | run_mode.SWP_NOSIZE
                                  | run_mode.SWP_NOACTIVATE)])

    def test_sinks_a_top_level_console_window(self):
        # Classic conhost: GetConsoleWindow is itself top-level.
        originals, calls = self._patch(30, {30: 0})
        try:
            self.assertTrue(run_mode._sink_console())
        finally:
            run_mode._kernel32, run_mode._user32 = originals
        self.assertEqual(calls[0][0], 30)
        self.assertEqual(calls[0][1], run_mode.HWND_BOTTOM)

    def test_no_console_window_is_a_no_op(self):
        originals, calls = self._patch(0, {})
        try:
            self.assertFalse(run_mode._sink_console())
        finally:
            run_mode._kernel32, run_mode._user32 = originals
        self.assertEqual(calls, [])


class TestSeekInterval(unittest.TestCase):
    """§12e: UP/DOWN move the seek interval along the 1, 2, 4, 8, 16, 32 %
    ladder, capped at both ends; LEFT/RIGHT step by the interval in force."""

    def test_ladder(self):
        self.assertEqual(run_mode.SEEK_INTERVALS, (1.0, 2.0, 4.0, 8.0, 16.0, 32.0))

    def test_up_steps_up_the_ladder(self):
        index = 0
        for expected in (1, 2, 3, 4, 5):
            index = run_mode.seek_interval_after(index, 1)
            self.assertEqual(index, expected)

    def test_down_steps_down_the_ladder(self):
        index = 5
        for expected in (4, 3, 2, 1, 0):
            index = run_mode.seek_interval_after(index, -1)
            self.assertEqual(index, expected)

    def test_capped_at_both_ends(self):
        self.assertEqual(run_mode.seek_interval_after(5, 1), 5)   # 32 % stays
        self.assertEqual(run_mode.seek_interval_after(0, -1), 0)  # 1 % stays


if __name__ == "__main__":
    unittest.main()