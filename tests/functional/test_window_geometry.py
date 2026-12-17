"""Functional suite: real mpv windows land exactly where the layout planned (§11, §15).

Runs the program in a child process (`tests/functional/sigint_driver.py`) with
the real mpv renderers, then enumerates the tile windows with GetWindowRect.
Needs mpv and ffprobe on PATH; it measures windows, not pixels, so a cluttered
screen does not matter.

The SIGINT case runs in its own process for two reasons: the interrupt raises
SIGINT in the child, so a run that has already failed - and restored the
previous handler - can never send the signal into the test runner and tear the
suite down; and the parent enforces the wall clock, terminating a kill-on-close
Job Object that owns the child and every mpv it launched when the case cannot
finish. The child measures both window snapshots against the PIDs it launched,
so a normal tyler session already running on the same desktop is never counted
as this case's tiles or survivors.
"""
import json
import os
import shutil
import subprocess
import unittest

from .support import (
    MEDIA,
    PYTHON,
    TCT,
    ensure_fixtures,
    new_case_job,
    release_case_job,
    rel,
    run_cli,
    spawn_in_case_job,
    write_config,
)

CACHE = os.path.join(TCT, "window_cache")
CONF = write_config("windows.yml",
    f"media-paths:\n  - {rel(MEDIA)}\n"
    "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
    "  - type: mpv-slideshow\n    file-extensions: [png, gif]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 4\n  tile-max: 4\n"
    f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")

DRIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sigint_driver.py")
ALIVE_SECONDS = 6
# Launching four tiles, the ALIVE_SECONDS dwell, the interrupt and run()'s own
# bounded shutdown plus the measurement grace; the parent terminates the case
# job when the case cannot finish, so a hung shutdown cannot hang the suite.
CASE_TIMEOUT = 60.0


def tile_plans(seed):
    """Rects the program says it will open, from a --dry-run with the same seed."""
    code, out = run_cli(["run", "--config", CONF, "--dry-run", "--seed", str(seed),
                        "--tile-min", "4", "--tile-max", "4"])
    if code != 0:
        raise AssertionError(f"dry run failed: {out}")
    plans = []
    for line in out.splitlines():
        if line.startswith("tile "):
            w, h, x, y = (int(v) for v in line.split(":")[1].split()[0]
                         .replace("x", " ").replace("+", " ").split())
            plans.append((x, y, w, h))
    return plans


class TestWindowGeometry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (shutil.which("mpv") and shutil.which("ffprobe")):
            raise unittest.SkipTest("mpv and ffprobe must be on PATH")
        ensure_fixtures()
        run_cli(["scan", "--config", CONF])

        cls.seed = 11
        cls.plans = tile_plans(cls.seed)
        cls.windows = []
        cls.exit_code = None
        cls.after_shutdown = []

        # The interrupt raises SIGINT in the child, inside run()'s own
        # shutdown path; the parent only enforces the wall clock. The child
        # measures the live and post-shutdown snapshots against the PIDs it
        # launched (sigint_driver.py), and terminates exactly those players
        # in its own finally.
        #
        # The driver is spawned into a kill-on-close Job Object (support.py):
        # when the wall clock runs out, proc.kill() alone would strand the mpv
        # players the driver launched - the driver never reaches its own
        # cleanup - so the timeout terminates the whole job first, then
        # collects the child's output.
        job = new_case_job()
        try:
            proc = spawn_in_case_job(
                job, [PYTHON, DRIVER, str(cls.seed), CONF, str(ALIVE_SECONDS)])
            try:
                out, err = proc.communicate(timeout=CASE_TIMEOUT)
            except subprocess.TimeoutExpired:
                release_case_job(job)
                job = None
                out, err = proc.communicate()
                raise AssertionError(
                    f"the sigint case did not finish within {CASE_TIMEOUT}s; "
                    f"child output: {(err or out).strip()}")
        finally:
            if job is not None:
                release_case_job(job)
        report = None
        for line in reversed(out.splitlines()):
            if line.startswith("REPORT "):
                report = json.loads(line[len("REPORT "):])
                break
        if report is None:
            raise AssertionError(
                f"sigint driver printed no report: {(err or out).strip()}")
        cls.exit_code = report["code"]
        cls.report = report
        cls.windows = [tuple(entry) for entry in report["windows_live"]]
        cls.after_shutdown = [tuple(entry) for entry in report["windows_after"]]

    def test_sigint_exits_cleanly(self):
        self.assertEqual(self.exit_code, 0)

    def test_shutdown_met_the_deadline_from_the_interrupt(self):
        """Spec §15 item 9: everything is gone within ~5 s of the Ctrl+C,
        measured from the interrupt itself, not from run()'s return - a slow
        shutdown cannot pass by finishing before the parent's timeout."""
        self.assertIs(self.report.get("shutdown_on_time"), True,
                      "shutdown was not observed within ~5 s of the "
                         "interrupt: "
                         f"{self.report.get('shutdown_missed')}")

    def test_one_window_per_tile_while_running(self):
        self.assertEqual(len(self.windows), len(self.plans),
                         "mpv did not open one window per tile")

    def test_each_window_is_exactly_its_planned_rect(self):
        for title, x, y, w, h in self.windows:
            origin = title.split("-")[1].split("x")
            want = next(p for p in self.plans
                        if (p[0], p[1]) == (int(origin[0]), int(origin[1])))
            self.assertEqual((w, h, x, y), (want[2], want[3], want[0], want[1]),
                             f"{title}: wanted {want[2]}x{want[3]}+{want[0]}+{want[1]}, "
                             f"got {w}x{h}+{x}+{y}")

    def test_no_window_survives_shutdown(self):
        self.assertEqual(self.after_shutdown, [],
                         "tile windows were still open after the program exited")


if __name__ == "__main__":
    unittest.main()