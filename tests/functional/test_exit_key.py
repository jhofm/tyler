"""Functional suite: the exit key closes every tile through the keyboard hook
(docs/tyler-spec.md §12a, §15).

Each case runs `src/mode_run.run` with the real mpv renderers in **its own process**
(`tests/functional/tile_driver.py`). A join timeout inside the same process is not
enough: if the hook misses the stop key the main thread is still inside the launch
loop and teardown never runs, so the parent enforces the wall clock and stops the
players the child started. Needs mpv and ffprobe on PATH.

What the suite proves beyond "the windows are gone":

* the stop went through mpv's IPC pipe - a player quit with `quit` exits 0, one
  killed with TerminateProcess exits 1 (§11c);
* a tile whose pipe cannot be opened is still stopped, by the renderer fallback;
* an unbound key does not stop anything, and it still reaches the focused player
  (mpv's own `p` pause works with the hook installed) - a hook that suppressed
  unbound keys would silence typing system-wide while tiles are running;
* a key the dispatch binds is suppressed before the player sees it;
* nothing relaunches after the stop.

Cleanup is by Job Object (§15): the parent creates a kill-on-close job before
spawning the driver and assigns the driver to it before the driver runs a
single instruction, so the job owns exactly the driver and the players it
launches (job membership is inherited). TerminateJobObject stops those - it
never reopens a bare PID, which Windows may have recycled to an unrelated
process by the time cleanup runs.

Six keys are bound in production (ESC, Q, SPACE, the seek keys LEFT/RIGHT
and the interval keys UP/DOWN);
the exit cases press **Q** only. An injected ESC is swallowed by tyler's hook,
but a terminal host that intercepts ESC (an agent harness, a vim-style shell)
reacts to the press before the hook swallows it and tears down the process
running the suite - which is exactly how this test used to fail. Q has no such
host attached to it, and a stray `q` on the prompt is harmless.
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

DRIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tile_driver.py")
TILES = 3
LAUNCH_TIMEOUT = 25
EXIT_TIMEOUT = 5
# §12e: the tolerated span of one LEFT/RIGHT step, in percent of the duration.
# The default interval is 1 % (UP/DOWN move it along 1, 2, 4, 8, 16, 32 %);
# mpv snaps the seek target back to the previous keyframe (floor), so a step
# measures 1 % ± one keyframe interval depending on which side of the
# target the landing falls. The fixtures encode with `-g 2` (a keyframe
# every two frames), which is ≤ 2.7 % even on the 3-second files; the bounds
# leave room for that snap plus measurement slack.
SEEK_STEP_MIN = 0.5
SEEK_STEP_MAX = 3.5
# Launching, pressing Q and closing three players; the parent kills the child if
# the case cannot finish, so a hung hook cannot hang the suite.
CASE_TIMEOUT = LAUNCH_TIMEOUT + EXIT_TIMEOUT + 30

CACHE = os.path.join(TCT, "esc_cache")
CONF = write_config("esc.yml",
    f"media-paths:\n  - {rel(MEDIA)}\n"
    "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
    "  - type: mpv-slideshow\n    file-extensions: [png, gif]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 3\n  tile-max: 3\n"
    f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")

@unittest.skipUnless(shutil.which("mpv") and shutil.which("ffprobe"),
                     "mpv and ffprobe must be on PATH")
class TestExitKey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ensure_fixtures()
        shutil.rmtree(CACHE, ignore_errors=True)
        code, out = run_cli(["scan", "--config", CONF])
        if code != 0:
            raise AssertionError(f"scan failed: {out}")

    def drive(self, case: str, seed: int) -> dict:
        """Run one case in a child process with a parent-enforced timeout (§15)."""
        job = new_case_job()
        self.addCleanup(release_case_job, job)
        proc = spawn_in_case_job(job, [PYTHON, DRIVER, case, str(seed), CONF])
        try:
            out, err = proc.communicate(timeout=CASE_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            self.fail(f"case {case!r} did not finish within {CASE_TIMEOUT}s; "
                      f"the case job owns the driver and its players and the "
                      f"cleanup terminates them; child output: {err.strip()}")

        if proc.returncode:
            self.fail(f"driver for {case!r} exited {proc.returncode}: "
                      f"{(err or out).strip()}")
        for line in reversed(out.splitlines()):
            if line.startswith("REPORT "):
                return json.loads(line[len("REPORT "):])
        self.fail(f"driver for {case!r} printed no report: {out.strip()}")

    def _check(self, report: dict) -> list:
        spawned = report["spawned"]
        if len(spawned) != TILES:
            self.fail(f"{len(spawned)} tiles launched, expected {TILES}")
        self.assertEqual(report["code"], 0)
        self.assertTrue(all(p["returncode"] is not None for p in spawned),
                        f"{sum(p['returncode'] is None for p in spawned)} tiles still running")
        self.assertEqual(report["windows_after"], [],
                         "tile windows were still open after Q")
        self.assertIsNot(report.get("shutdown_on_time"), False,
                         "shutdown missed the ~5 s deadline measured from the "
                         "Q press (spec §15 item 9): "
                         f"{report.get('shutdown_missed')}")
        return spawned

    def _pause_flags(self, report: dict) -> list:
        """The reported pause flags, validated: every entry must be a boolean.

        A None means the IPC read failed; that must not pass for "mpv did not
        pause" - the pause probes only mean something if the read succeeded.
        """
        paused = report["paused"]
        self.assertTrue(all(isinstance(flag, bool) for flag in paused),
                        f"pause flags {paused}: a non-boolean means an IPC read "
                        f"failed, which is not a pause verdict")
        return paused

    def test_the_exit_key_closes_every_tile_with_a_tile_focused(self):
        report = self.drive("focused", 11)
        self._check(report)

    def test_the_exit_key_closes_every_tile_with_no_tile_focused(self):
        """The hook is global: no tile window has to hold the focus (§12a)."""
        report = self.drive("unfocused", 13)
        self._check(report)

    def test_tiles_quit_gracefully_over_their_ipc_pipe(self):
        """mpv exits 0 on `quit` and 1 when killed; only the pipe path is graceful."""
        spawned = self._check(self.drive("unfocused", 17))
        codes = sorted(p["returncode"] for p in spawned)
        self.assertEqual(codes, [0] * TILES,
                         f"exit codes {codes}: a tile was killed instead of quit")

    def test_a_tile_without_a_usable_pipe_is_stopped_by_the_renderer(self):
        """The fallback: if the IPC pipe cannot be opened, terminate the process."""
        spawned = self._check(self.drive("no_pipe", 19))
        codes = sorted(p["returncode"] for p in spawned)
        self.assertEqual(codes, [1] * TILES,
                         "with no pipe the tiles must be terminated, not quit")

    def test_an_unbound_key_still_reaches_the_focused_player(self):
        """tyler forwards every key it does not bind (§12a): mpv's own `p` pause
        works while tiles are up. A hook that returned nonzero for unbound keys
        would silence typing everywhere the run is live."""
        report = self.drive("unbound", 29)
        self._check(report)
        self.assertTrue(any(self._pause_flags(report)),
                        "mpv never received the unbound key 'p'")

    def test_a_bound_key_is_swallowed_before_the_player_sees_it(self):
        """A key the dispatch binds never reaches the focused mpv (§12a). `p` is
        mpv's pause, so binding it in a probe hook proves the suppression: if the
        hook forwarded a bound key, the tile would pause."""
        report = self.drive("bound", 31)
        self._check(report)
        self.assertTrue(report["presses"], "the probe hook never saw the press")
        self.assertFalse(any(self._pause_flags(report)),
                         "a bound key reached mpv and paused a tile")

    def test_an_unbound_key_does_not_stop_anything(self):
        report = self.drive("idle", 23)
        self.assertEqual(report["alive_after_unbound"], TILES,
                         "F15 stopped tiles; ESC, Q, SPACE, LEFT and RIGHT "
                         "are the bindings")
        self._check(report)

    def test_space_replaces_the_tiles_with_a_distinct_layout(self):
        """SPACE relayouts the tileset (§12d): the initial tiles are retired and
        fresh ones take their place, each launched under a freshly drawn registry
        id so the new tiles' IPC pipes cannot collide with the old tiles' at a
        shared rect origin. Afterwards Q still stops everything."""
        report = self.drive("space", 37)
        rel = report.get("relayout")
        self.assertIsNotNone(rel, "the space case recorded no relayout facts")
        self.assertEqual(report["code"], 0)
        self.assertEqual(rel["initial_count"], TILES,
                         "the case did not start with the expected tiles")
        self.assertTrue(rel["initial_dead"],
                        "the initial tiles were not retired by the relayout")
        self.assertEqual(rel["relayout_count"], TILES,
                         "the relayout did not replace every tile")
        self.assertEqual(rel["relayout_alive"], rel["relayout_count"],
                         "a new tile died instead of replacing an old one")
        self.assertTrue(rel["distinct_pipes"],
                        "new tiles reused an IPC pipe name (id collision)")
        # Process and pipe counts alone would also pass for a restart of the
        # same media at the same rects: compare the sorted (rect, media) pairs
        # of both batches, the same fingerprint run.layout_signature (§12d).
        initial_pairs = rel.get("initial_pairs")
        relayout_pairs = rel.get("relayout_pairs")
        self.assertIsNotNone(initial_pairs,
                             "the driver reported no initial (rect, media) pairs")
        self.assertIsNotNone(relayout_pairs,
                             "the driver reported no relayout (rect, media) pairs")
        self.assertEqual(len(relayout_pairs), TILES,
                         "the relayout batch does not have one pair per tile")
        self.assertNotEqual(initial_pairs, relayout_pairs,
                            "the relayout kept the same media at the same rects")
        # The replacements launch at the off-screen staging corner (§12d), so
        # a window that never got moved onto its rect would be invisible -
        # the driver measured every replacement window's rect after the swap.
        self.assertEqual(rel.get("window_rect_errors"), [],
                         "a replacement window is not on its rect: "
                         f"{rel.get('window_rect_errors')}")
        # After Q everything is down again, exactly like the exit-key cases.
        self.assertEqual(report["windows_after"], [],
                         "tile windows were still open after Q")
        self.assertTrue(all(p["returncode"] is not None for p in report["spawned"]),
                        "a tile was still running after Q")
        self.assertIsNot(report.get("shutdown_on_time"), False,
                         "shutdown missed the ~5 s deadline measured from the "
                         "Q press (spec §15 item 9): "
                         f"{report.get('shutdown_missed')}")

    def test_the_arrow_keys_step_the_video_tiles_and_skip_slideshows(self):
        """§12e: LEFT/RIGHT move every video tile's play position by the
        default 1 % interval per press, and only the video tiles are
        addressed - the slideshow tile's pipe receives no seek and its
        position never moves. Seed 29 draws two videos and one slideshow
        from the fixture pool. The tiles are paused and seeded at 50 %
        first, so the measured step is the press alone; a step this close
        to 1 % also proves the keys were swallowed before mpv (its own
        LEFT/RIGHT bindings seek ±5 s)."""
        report = self.drive("seek", 29)
        self._check(report)
        seek = report.get("seek")
        self.assertIsNotNone(seek, "the seek case recorded no facts")
        self.assertGreaterEqual(seek["video_count"], 1,
                                "the draw had no video tile to step")
        self.assertGreaterEqual(seek["slide_count"], 1,
                                "the draw had no slideshow tile to skip")
        # Every relative-percent seek went to a video pipe, and every video
        # pipe was addressed by at least one of them.
        self.assertEqual(seek["seek_pipes"], seek["video_pipes"],
                         "a seek reached a non-video tile, or a video tile "
                         "was never addressed")
        for before, left, right in zip(seek["before"], seek["after_left"],
                                       seek["after_right"]):
            self.assertTrue(all(v is not None for v in (before, left, right)),
                            f"positions {before}, {left}, {right}: a percent-pos "
                            f"read failed, which is not a step verdict")
            back = before - left
            forward = right - left
            self.assertTrue(SEEK_STEP_MIN <= back <= SEEK_STEP_MAX,
                            f"LEFT moved the tile by {back:.1f} %, expected "
                            f"~{SEEK_STEP_MIN}..{SEEK_STEP_MAX} %")
            self.assertTrue(SEEK_STEP_MIN <= forward <= SEEK_STEP_MAX,
                            f"RIGHT moved the tile by {forward:.1f} %, expected "
                            f"~{SEEK_STEP_MIN}..{SEEK_STEP_MAX} %")
        self.assertTrue(all(v is not None for v in seek["slides_before"]),
                        f"slideshow positions {seek['slides_before']}: a "
                        f"percent-pos read failed")
        self.assertEqual(seek["slides_before"], seek["slides_after"],
                         "a seek reached the slideshow tile")

    def test_a_stop_during_relayout_hands_both_batches_to_shutdown(self):
        """Q pressed while a SPACE relayout is in flight ends the relayout and
        shuts both batches down (§12d, §15 item 9): every player - old and
        newly launched - exits, no window survives, all within the ~5 s
        deadline measured from the press. The relayout's window wait and raise
        retries poll the stop flag, and the old batch retires through the same
        concurrent one-deadline stop machinery normal shutdown uses."""
        report = self.drive("space_stop", 37)
        rel = report.get("relayout")
        self.assertIsNotNone(rel, "the space_stop case recorded no relayout facts")
        self.assertEqual(report["code"], 0)
        self.assertEqual(rel["initial_count"], TILES)
        self.assertTrue(rel["in_flight_at_press"],
                        "Q landed before the relayout launched anything")
        self.assertGreater(rel["spawned_total"], rel["initial_count"],
                           "the relayout launched nothing new")
        self.assertTrue(all(p["returncode"] is not None for p in report["spawned"]),
                        "a tile from either batch was still running after the stop")
        self.assertEqual(report["windows_after"], [],
                         "tile windows were still open after the stop")
        self.assertIsNot(report.get("shutdown_on_time"), False,
                         "shutdown missed the ~5 s deadline measured from the "
                         "Q press (spec §15 item 9): "
                         f"{report.get('shutdown_missed')}")


if __name__ == "__main__":
    unittest.main()
