"""Functional suite: renderer process lifecycle (docs/tyler-spec.md §12, §15 item 8).

A stub renderer stands in for mpv, so no real player is launched; the process
handling, the SIGINT path and the failure budget are the program's own code.
"""
import os
import signal
import subprocess
import sys
import threading
import time
import unittest

from .support import MEDIA, ROOT, TCT, rel, ensure_fixtures, run_cli, write_config

from src import config
import src.mode_run as run_mode
from src.config import load_config
from src.media import MediaItem

CACHE = TCT + "/lifecycle_cache"
# The scan runs through the real CLI (a renderer the stub can stand in for is fine
# there); the stub is injected only for the in-process run below.
SCAN_CONF = write_config("lifecycle_scan.yml",
    f"media-paths:\n  - {rel(MEDIA)}\n"
    "renderers:\n  - type: mpv-video\n    file-extensions: [png, gif, mp4]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 5\n  tile-max: 5\n"
    f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")
RUN_CONF = write_config("lifecycle_run.yml",
    f"media-paths:\n  - {rel(MEDIA)}\n"
    "renderers:\n  - type: stub\n    file-extensions: [png, gif, mp4]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 5\n  tile-max: 5\n"
    f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")


# The interrupt workers wait on these instead of sleeping fixed times: a
# loaded machine can outlast any sleep, and a worker that indexes an empty
# `started` or misses its window dies silently - no SIGINT, no assertions,
# the test stuck on the sleepers. A missed wait is recorded in _worker_error
# and the SIGINT still fires, so the case fails with a message instead.
FIRST_LAUNCH_TIMEOUT = 30.0
REPLACE_TIMEOUT = 20.0


class StubRenderer:
    """launch() spawns a detached sleeper; lifetime 0.3 means the tile dies at once."""

    def __init__(self, lifetime=120):
        self.lifetime = lifetime
        self.procs = []
        self.started = []          # (rect, media path, proc)
        self.launches = 0
        self.terminates = 0
        # Set once the first tile is up, so an interrupt worker can wait for
        # a launchable state instead of guessing how long the launch takes.
        self.first_launch = threading.Event()

    def get_default_config(self):
        return {"file-extensions": {"png", "gif", "mp4"}}

    def launch(self, item, rect, cfg, tile_id):
        self.launches += 1
        proc = subprocess.Popen([sys.executable, "-c",
                                 f"import time;time.sleep({self.lifetime})"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        self.started.append((rect, item.path, proc))
        self.first_launch.set()
        return proc

    def terminate(self, proc):
        self.terminates += 1
        if proc.poll() is None:
            proc.kill()

    def survivors(self):
        return sum(1 for p in self.procs if p.poll() is None)


def setUpModule():
    ensure_fixtures()
    run_cli(["scan", "--config", SCAN_CONF])


class RendererLifecycleTest(unittest.TestCase):
    """Runs src/mode_run.run in-process with the stub swapped in for the renderer plugin."""

    def setUp(self):
        self.stub = StubRenderer()
        self._signal_thread = None
        # An interrupt worker records why it could not do its job here; the
        # tests assert it is still None so a missed launch or interrupt fails
        # the case with a message instead of stalling on the sleepers.
        self._worker_error = None
        # Set by _stop_worker: ends the worker's waits immediately and
        # suppresses its SIGINT, so a worker left waiting after an early
        # run() return cannot raise into a later test.
        self._worker_cancel = threading.Event()
        original = config.load_plugin

        def load(directory, name, classname, label):
            if label == "renderer" and name == "stub":
                return self.stub
            return original(directory, name, classname, label)

        config.load_plugin = run_mode.load_plugin = load
        self.addCleanup(setattr, config, "load_plugin", original)
        self.addCleanup(setattr, run_mode, "load_plugin", original)
        previous_handler = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, previous_handler)
        # run() restores whatever SIGINT handler was active when it was called,
        # so make that a safe one. A worker thread's raise_signal(SIGINT) is not
        # delivered at raise time: Python processes it on the main thread at an
        # arbitrary later bytecode boundary. If run() has already returned by
        # then, the default handler is in place and the stray signal surfaces as
        # KeyboardInterrupt in whichever test runs next - these tests sort
        # immediately before test_slideshow_cli, whose run_cli blocks in
        # subprocess.run, exactly where a deferred SIGINT lands. The interrupt
        # tests are unaffected: run() installs its own handler while it runs,
        # and tearDown cancels the worker and joins it - a cancelled worker
        # never raises - so it is gone before this cleanup puts the default
        # handler back.
        signal.signal(signal.SIGINT, lambda sig, frame: None)
        # The configs carry repo-root-relative media/cache paths (rel()); tyler
        # resolves those against the working directory it was launched from, so
        # pin cwd to ROOT for the load. Otherwise the directory this test process
        # was started from leaks into the resolved paths (run from tests/ and
        # tests/testmedia doubles to tests/tests/testmedia), the pool comes up
        # empty and run() exits 3 before any tile launches. The subprocess-based
        # tests pin cwd the same way (run_cli / driver Popen, cwd=ROOT); this is
        # the only test that calls run() in-process.
        cwd = os.getcwd()
        os.chdir(ROOT)
        try:
            self.config = load_config(RUN_CONF)
        finally:
            os.chdir(cwd)

    def _wait_cancellable(self, predicate, timeout):
        """Poll `predicate` until true or `timeout` elapses; False if cancelled.

        The worker waits in small steps so a cancel from teardown ends the
        wait immediately instead of after the full timeout.
        """
        deadline = time.monotonic() + timeout
        while True:
            if self._worker_cancel.is_set():
                return False
            if predicate():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _stop_worker(self):
        """Cancel the interrupt worker and wait for it to exit.

        run() can return early - a failed launch or an exhausted pool exits
        before the worker's first-launch wait (30 s) or replacement wait
        (20 s) ends. The cancel flag ends those waits and suppresses the
        worker's SIGINT, so no signal can be delivered after the cleanup
        restores the default handler and lands in a later test; the join
        then proves the worker is gone before cleanup runs.
        """
        self._worker_cancel.set()
        thread = getattr(self, "_signal_thread", None)
        if thread is not None:
            thread.join(timeout=10)

    def tearDown(self):
        self._stop_worker()
        for proc in self.stub.procs:
            try:
                proc.kill()
            except OSError:
                pass

    def run_exit_code(self, seed):
        try:
            return run_mode.run(self.config, False, False, seed)
        except SystemExit as exc:
            return exc.code

    def interrupt_after_first_launch(self, settle=0.5):
        """SIGINT once the first tile is up and `settle` seconds later.

        Waiting on the stub's first-launch event instead of a fixed sleep
        keeps the interrupt from racing the launch on a slow machine, so the
        run always has tiles to stop when the signal lands.
        """
        def raise_later():
            try:
                if not self._wait_cancellable(self.stub.first_launch.is_set,
                                              FIRST_LAUNCH_TIMEOUT):
                    if not self._worker_cancel.is_set():
                        self._worker_error = "the first tile never launched"
                    return
                # Cancellable sleep: a cancel during the settle window ends
                # the worker here instead of after the full settle.
                self._worker_cancel.wait(settle)
            finally:
                # A cancelled worker stays silent; a timed-out or crashed one
                # still raises so run() cannot hang on the sleepers.
                if not self._worker_cancel.is_set():
                    signal.raise_signal(signal.SIGINT)
        self._signal_thread = threading.Thread(target=raise_later, daemon=True)
        self._signal_thread.start()


class TestShutdown(RendererLifecycleTest):
    def test_sigint_exits_cleanly_and_terminates_every_child(self):
        self.interrupt_after_first_launch()
        code = self.run_exit_code(1)
        time.sleep(0.5)
        self.assertIsNone(self._worker_error, "the interrupt worker failed")
        self.assertEqual(code, 0, "Ctrl+C must exit 0")
        self.assertGreater(self.stub.launches, 0, "no tiles were launched")
        self.assertEqual(self.stub.terminates, self.stub.launches,
                         "a launched tile was never terminated")
        self.assertEqual(self.stub.survivors(), 0, "a tile window survived shutdown")

    def test_a_cancelled_worker_exits_without_raising_sigint(self):
        # run() can return before the worker's first-launch wait ends (a
        # failed launch, an exhausted pool): teardown cancels the worker and
        # it must exit without raising SIGINT - a late raise would land in
        # the next test, after cleanup restored the default handler.
        raised = []
        signal.signal(signal.SIGINT, lambda sig, frame: raised.append(sig))
        self.interrupt_after_first_launch()
        # Let the worker reach its 30 s first-launch wait; the stub never
        # launches, so only the cancel flag can end it.
        time.sleep(0.3)
        self.assertTrue(self._signal_thread.is_alive(),
                        "the worker ended before its wait")
        self._stop_worker()
        self.assertFalse(self._signal_thread.is_alive(),
                         "the cancelled worker never exited")
        self.assertEqual(raised, [], "a cancelled worker raised SIGINT")


class TestFailureHandling(RendererLifecycleTest):
    def test_a_dead_tile_is_replaced_and_its_media_is_not_reused(self):
        def kill_then_stop():
            try:
                # Wait for the first tile instead of sleeping a fixed time:
                # indexing an empty `started` would kill the worker silently
                # - no SIGINT, no assertions, the test stuck on the sleepers.
                if not self._wait_cancellable(self.stub.first_launch.is_set,
                                              FIRST_LAUNCH_TIMEOUT):
                    if not self._worker_cancel.is_set():
                        self._worker_error = "the first tile never launched"
                    return
                killed_rect = self.stub.started[0][0]
                self.stub.started[0][2].kill()
                # The main loop replaces the dead tile on a later poll; wait
                # (bounded) for that launch so the SIGINT never races the
                # replacement the assertions below check for.
                replaced = self._wait_cancellable(
                    lambda: any(rect == killed_rect for rect, _, _ in self.stub.started[1:]),
                    REPLACE_TIMEOUT)
                if not replaced and not self._worker_cancel.is_set():
                    self._worker_error = "the dead tile was never replaced"
            finally:
                # A cancelled worker stays silent; a timed-out or crashed one
                # still raises so run() cannot hang on the sleepers.
                if not self._worker_cancel.is_set():
                    signal.raise_signal(signal.SIGINT)

        self._signal_thread = threading.Thread(target=kill_then_stop, daemon=True)
        self._signal_thread.start()
        self.run_exit_code(5)
        time.sleep(0.5)
        self.assertIsNone(self._worker_error, "the interrupt worker failed")

        killed_rect, killed_path, _ = self.stub.started[0]
        in_that_rect = [path for rect, path, _ in self.stub.started if rect == killed_rect]
        replacement = in_that_rect[1] if len(in_that_rect) > 1 else None
        self.assertIsNotNone(replacement, "the dead tile was never replaced")
        self.assertNotEqual(replacement, killed_path)
        self.assertEqual([p for _, p, _ in self.stub.started].count(killed_path), 1,
                         "the killed file was relaunched")

    def test_endless_deaths_end_at_the_failure_budget(self):
        """§12: a dead tile is always replaceable - when the unused pool is empty
        the pool is replenished (§10.4 repeats), so only the budget ends the run.
        The budget is lowered here: five stub tiles die per poll cycle, and the
        real 100-failure budget is pinned by the large-pool case below."""
        self.stub.lifetime = 0.3
        run_mode.MAX_FAILURES = 12
        self.addCleanup(setattr, run_mode, "MAX_FAILURES", 100)
        self.assertEqual(self.run_exit_code(2), 5)
        # 5 tiles launch, then every death is replaced until the 12th failure
        # trips the budget: 5 + (12 - 1) launches.
        self.assertEqual(self.stub.launches,
                         self.config.layout.tile_max + run_mode.MAX_FAILURES - 1)

    def test_a_repeated_tileset_replaces_a_dead_tile_with_the_same_media(self):
        """§12 step 5 with a §10.4 tileset: every pool item is already on screen,
        so the dead tile's replacement is drawn from the whole pool again - the
        tileset's only media returns, instead of the run ending."""
        only = [MediaItem("only.mp4", 1600, 900, "16:9", 0.5, None)]
        original_pool = run_mode.load_pool
        run_mode.load_pool = lambda cfg, tops, renderers, explicit=None: list(only)
        self.addCleanup(setattr, run_mode, "load_pool", original_pool)

        def kill_then_stop():
            try:
                if not self._wait_cancellable(self.stub.first_launch.is_set,
                                              FIRST_LAUNCH_TIMEOUT):
                    if not self._worker_cancel.is_set():
                        self._worker_error = "the first tile never launched"
                    return
                killed_rect = self.stub.started[0][0]
                self.stub.started[0][2].kill()
                replaced = self._wait_cancellable(
                    lambda: any(rect == killed_rect for rect, _, _ in self.stub.started[1:]),
                    REPLACE_TIMEOUT)
                if not replaced and not self._worker_cancel.is_set():
                    self._worker_error = "the dead tile was never replaced"
            finally:
                if not self._worker_cancel.is_set():
                    signal.raise_signal(signal.SIGINT)

        self._signal_thread = threading.Thread(target=kill_then_stop, daemon=True)
        self._signal_thread.start()
        code = self.run_exit_code(5)
        time.sleep(0.5)
        self.assertIsNone(self._worker_error, "the interrupt worker failed")
        self.assertEqual(code, 0, "Ctrl+C must exit 0")

        killed_rect, killed_path, _ = self.stub.started[0]
        in_that_rect = [path for rect, path, _ in self.stub.started if rect == killed_rect]
        self.assertGreaterEqual(len(in_that_rect), 2, "the dead tile was never replaced")
        self.assertEqual(in_that_rect[1], killed_path,
                         "the only media of a repeated tileset must come back")

    def test_the_budget_is_finite_even_with_a_large_pool(self):
        big_pool = [MediaItem(f"M{i}.mp4", 1600, 900, "16:9", 0.5, None)
                    for i in range(200)]
        self.stub.lifetime = 0.3
        original_pool = run_mode.load_pool
        run_mode.load_pool = lambda cfg, tops, renderers, explicit=None: list(big_pool)
        self.addCleanup(setattr, run_mode, "load_pool", original_pool)
        self.assertEqual(self.run_exit_code(3), 5)
        self.assertEqual(self.stub.launches,
                         self.config.layout.tile_max + run_mode.MAX_FAILURES - 1)


if __name__ == "__main__":
    unittest.main()
