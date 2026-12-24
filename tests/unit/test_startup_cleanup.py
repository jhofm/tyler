"""Unit tests for the startup/relaunch cleanup guard (docs/tyler-spec.md §12a).

These do not launch real mpv windows; they replace the renderer plugin with a fake one
so a launch can fail or receive SIGINT after an earlier tile is already registered.
"""
import os
import shutil
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.cache import cache_file, write_cache
from src.config import Config, LayoutConfig, RendererConfig, ScanConfig
from src.exit_hook import KeyDispatch
from src.layouts import pack
from src.media import MediaItem
from src.mode_run import run


class FakeProc:
    def __init__(self, id: int, die_next: bool = False):
        self.id = id
        self.pid = id  # the tile registry keys instances by their real process id
        self.die_next = die_next
        self.terminated = False

    def poll(self):
        if self.terminated:
            return 0
        if self.die_next:
            self.die_next = False
            return 0
        return None

    def terminate(self):
        self.terminated = True


class FakeRenderer:
    def __init__(self):
        self.options = {}
        self.procs = []
        self.launches = 0
        self.signal_handler = None
        self.signal_launch = 0
        self.double_signal = False
        self.second_signal_fired = False
        self.fail_launch = 0
        self.die_launches = set()

    @staticmethod
    def get_default_config() -> dict:
        return {"file-extensions": {"png"}, "min-images": 1}

    def validate(self, options: dict) -> None:
        pass

    def claims(self, item) -> bool:
        return True

    def group(self, items: list) -> list:
        return [[item] for item in items]

    def files(self, item) -> list:
        return [item.path]

    def extra_flags(self) -> list:
        return []

    def command(self, item, rect, cfg, tile_id) -> list:
        return ["fake-renderer", f"--geometry={rect.w}x{rect.h}+{rect.x}+{rect.y}", item.path]

    def launch(self, item, rect, cfg, tile_id):
        self.launches += 1

        if self.fail_launch and self.launches == self.fail_launch:
            raise OSError(f"fake launch {self.launches} failed")

        proc = FakeProc(self.launches, self.launches in self.die_launches)
        self.procs.append(proc)

        if self.signal_handler is not None and self.launches == self.signal_launch:
            try:
                self.signal_handler(signal.SIGINT, None)
            except BaseException:
                proc.terminate()
                raise

        return proc

    def terminate(self, proc) -> None:
        if (self.double_signal and self.signal_handler is not None
                and not self.second_signal_fired):
            # The second Ctrl+C lands mid-shutdown: terminate() runs from
            # dispatch.stop_all() while run()'s on_sigint is still installed,
            # so the interrupt genuinely arrives during cleanup, not before it.
            self.second_signal_fired = True
            self.signal_handler(signal.SIGINT, None)
        proc.terminate()

    def cleanup(self, proc) -> None:
        pass


class FakeHook:
    def __init__(self, dispatch):
        self.dispatch = dispatch

    def install(self) -> bool:
        return False

    def uninstall(self) -> None:
        pass


class CloseRaisingDispatch(KeyDispatch):
    """Real dispatch whose IPC teardown fails, like a broken pipe would."""

    def close_ipc(self) -> None:
        raise RuntimeError("fake ipc close failed")


class StartupCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp_dirs = []
        # A run that ends badly could leave its flag-only SIGINT handler
        # installed; keep every test from poisoning the session's Ctrl+C.
        self._original_sigint = signal.getsignal(signal.SIGINT)

    def tearDown(self):
        signal.signal(signal.SIGINT, self._original_sigint)
        for path in self.temp_dirs:
            shutil.rmtree(path, ignore_errors=True)

    def make_cfg(self, renderer):
        root = os.path.abspath(tempfile.mkdtemp(prefix="tyler-startup-"))
        cache = os.path.abspath(tempfile.mkdtemp(prefix="tyler-startup-cache-"))
        self.temp_dirs.extend([root, cache])

        rels = ["a.png", "b.png", "c.png"]
        # load_pool skips a cached row whose file is gone (§13), so the fake media
        # has to exist on disk.
        for rel in rels:
            with open(os.path.join(root, rel), "wb") as handle:
                handle.write(b"fake media")
        entries = {
            rel: MediaItem(os.path.join(root, rel), 1000, 1000, "1:1", 0.5, None)
            for rel in rels
        }
        write_cache(cache_file(cache, root), root, rels, entries)

        cfg = Config(
            media_paths=[root],
            renderers=[RendererConfig("fake", {"file-extensions": {"png"}, "min-images": 1})],
            layout=LayoutConfig("pack", 39, 2, 2),
            scan=ScanConfig(cache, 0, {"png"}, 1),
            mpv_path="fake-mpv",
            ffprobe_path="fake-ffprobe",
        )

        def fake_load_plugin(directory, name, classname, label):
            if directory == "layouts":
                return pack.Layout()
            return renderer

        return cfg, fake_load_plugin

    def run_with_fake_renderer(self, cfg, fake_load_plugin):
        with patch.object(sys.modules["src.mode_run"], "load_plugin", fake_load_plugin), \
             patch.object(sys.modules["src.mode_run"], "work_area", lambda: (1000, 1000, 0, 0)), \
             patch.object(sys.modules["src.mode_run"], "require_on_path", lambda *args: "fake-mpv"), \
             patch.object(sys.modules["src.mode_run"].time, "sleep", lambda *args: None), \
             patch.object(sys.modules["src.mode_run"], "KeyboardHook", FakeHook):
            return run(cfg, dry_run=False, verbose=False, seed=1)

    def test_failed_startup_launch_stops_earlier_tiles(self):
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.fail_launch = 2

        with self.assertRaises(SystemExit):
            self.run_with_fake_renderer(cfg, fake_load_plugin)

        self.assertEqual(len(renderer.procs), 1)
        self.assertTrue(renderer.procs[0].terminated)

    def test_sigint_during_startup_stops_started_and_untracked_tiles(self):
        """§12a: SIGINT only raises the stop flag, so the in-flight launch is
        registered before shutdown runs - the player started after the interrupt
        is tracked and stopped, not orphaned."""
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.signal_launch = 2

        def patched_signal(signum, handler):
            renderer.signal_handler = handler

        with patch.object(sys.modules["src.mode_run"].signal, "signal", patched_signal):
            code = self.run_with_fake_renderer(cfg, fake_load_plugin)

        self.assertEqual(code, 0)
        self.assertEqual(len(renderer.procs), 2)
        self.assertTrue(all(proc.terminated for proc in renderer.procs))

    def test_a_second_sigint_does_not_interrupt_cleanup(self):
        """Two Ctrl+C in a row stop everything once, without raising out of cleanup."""
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.signal_launch = 2
        renderer.double_signal = True

        def patched_signal(signum, handler):
            renderer.signal_handler = handler

        with patch.object(sys.modules["src.mode_run"].signal, "signal", patched_signal):
            code = self.run_with_fake_renderer(cfg, fake_load_plugin)

        self.assertEqual(code, 0)
        self.assertEqual(len(renderer.procs), 2)
        self.assertTrue(all(proc.terminated for proc in renderer.procs))

    def test_sigint_during_relaunch_stops_old_and_untracked_new_tile(self):
        """§12a: the Ctrl+C lands while the replacement is still launching. The
        new player is registered before shutdown, so it is stopped too."""
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.die_launches = {1}
        renderer.signal_launch = 3

        def patched_signal(signum, handler):
            renderer.signal_handler = handler

        with patch.object(sys.modules["src.mode_run"].signal, "signal", patched_signal):
            code = self.run_with_fake_renderer(cfg, fake_load_plugin)

        self.assertEqual(code, 0)
        self.assertEqual(len(renderer.procs), 3)
        self.assertTrue(renderer.procs[1].terminated, "the second tile was left running")
        self.assertTrue(renderer.procs[2].terminated,
                        "the tile launched after Ctrl+C was left running")

    def test_the_sigint_handler_is_restored_even_when_close_ipc_raises(self):
        """A raising close_ipc still surfaces its error, but the previous SIGINT
        handler must be restored first - otherwise the in-process caller is left
        with the flag-only handler that silently consumes Ctrl+C."""
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.signal_launch = 1              # stop the run after the first tile

        original = signal.getsignal(signal.SIGINT)
        real_signal = signal.signal

        def spy_signal(signum, handler):
            renderer.signal_handler = handler
            return real_signal(signum, handler)

        with patch.object(sys.modules["src.mode_run"], "load_plugin", fake_load_plugin), \
             patch.object(sys.modules["src.mode_run"], "work_area", lambda: (1000, 1000, 0, 0)), \
             patch.object(sys.modules["src.mode_run"], "require_on_path", lambda *args: "fake-mpv"), \
             patch.object(sys.modules["src.mode_run"].time, "sleep", lambda *args: None), \
             patch.object(sys.modules["src.mode_run"], "KeyboardHook", FakeHook), \
             patch.object(sys.modules["src.mode_run"], "KeyDispatch", CloseRaisingDispatch), \
             patch.object(sys.modules["src.mode_run"].signal, "signal", spy_signal):
            with self.assertRaises(RuntimeError):
                run(cfg, dry_run=False, verbose=False, seed=1)

        self.assertIs(signal.getsignal(signal.SIGINT), original,
                      "the flag-only SIGINT handler outlived a failed run")

    def test_the_sigint_handler_is_restored_when_the_run_ends(self):
        """§12a: an in-process caller keeps its own Ctrl+C behaviour afterwards,
        including when the run ends in a runtime failure."""
        renderer = FakeRenderer()
        cfg, fake_load_plugin = self.make_cfg(renderer)
        renderer.fail_launch = 2                      # the run dies in the launch loop

        installed = []
        def patched_signal(signum, handler):
            installed.append(handler)
            return signal.getsignal(signum)

        original = signal.getsignal(signal.SIGINT)
        with patch.object(sys.modules["src.mode_run"].signal, "signal", patched_signal):
            with self.assertRaises(SystemExit):
                self.run_with_fake_renderer(cfg, fake_load_plugin)

        self.assertEqual(len(installed), 2, "run installed the handler but did not restore it")
        self.assertIsNot(installed[0], original)
        self.assertIs(installed[1], original)


if __name__ == "__main__":
    unittest.main()
