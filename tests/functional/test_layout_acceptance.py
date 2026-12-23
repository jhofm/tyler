"""Functional suite: layout acceptance criteria from docs/tyler-spec.md §15.

Runs the program with --dry-run and inspects the rects it reports, plus the two
degenerate-layout paths that only the program can produce.
"""
import re
import unittest

from .support import MEDIA, TCT, rel, ensure_fixtures, run_cli, write_config

import src.mode_run as run_mode
from src.config import load_config

CACHE = TCT + "/layout_cache"
CONF = write_config("layout.yml",
    f"media-paths:\n  - {rel(MEDIA)}\n"
    "renderers:\n  - type: mpv-video\n    file-extensions: [png, gif, mp4]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
    f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")

TILE_RE = re.compile(r"tile \d+: (\d+)x(\d+)\+(\d+)\+(\d+).*?(\d+)x(\d+)[_.]")


def setUpModule():
    ensure_fixtures()
    run_cli(["scan", "--config", CONF])


def tiles(seed, tile_min=6, tile_max=6):
    """Every (w, h, x, y, media_w, media_h) the dry run reports."""
    code, out = run_cli(["run", "--config", CONF, "--dry-run", "--seed", str(seed),
                        "--tile-min", str(tile_min), "--tile-max", str(tile_max)])
    if code != 0:
        raise AssertionError(f"run failed (exit {code}): {out}")
    return [tuple(int(v) for v in m.groups()) for m in TILE_RE.finditer(out)]


class TestLayoutGeometry(unittest.TestCase):
    def test_tiles_are_disjoint_and_inside_the_work_area(self):
        W, H, ox, oy = run_mode.work_area()
        rects = tiles(12)
        self.assertGreater(len(rects), 1)
        for w, h, x, y, _, _ in rects:
            self.assertGreaterEqual(x, ox)
            self.assertGreaterEqual(y, oy)
            self.assertLessEqual(x + w, ox + W)
            self.assertLessEqual(y + h, oy + H)
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                w1, h1, x1, y1, *_ = rects[i]
                w2, h2, x2, y2, *_ = rects[j]
                overlap = x1 < x2 + w2 and x2 < x1 + w1 and y1 < y2 + h2 and y2 < y1 + h1
                self.assertFalse(overlap, f"tiles {i} and {j} overlap")

    def test_tile_ratio_matches_its_media_within_2_percent(self):
        for tile_w, tile_h, _, _, media_w, media_h in tiles(11, 6, 15):
            want = media_w / media_h
            self.assertLessEqual(abs(tile_w / tile_h - want) / want, 0.02)

    def test_tile_sides_respect_min_cell_and_the_windows_minimum(self):
        for w, h, *_ in tiles(7):
            self.assertGreaterEqual(w, 60)
            self.assertGreaterEqual(h, 39)

    def test_tile_count_is_what_the_flags_allow(self):
        for seed in range(8):
            count = len(tiles(seed, 4, 10))
            self.assertTrue(4 <= count <= 10, f"seed {seed}: {count} tiles")

    def test_seeded_runs_are_reproducible(self):
        self.assertEqual(tiles(5), tiles(5))

    def test_a_degenerate_work_area_is_rejected(self):
        self._assert_area_rejected(1, 1, "degenerate work area 1x1")

    def test_more_tiles_than_work_area_pixels_is_rejected(self):
        self._assert_area_rejected(2, 2, "cannot place 6 tiles in a 2x2 work area")

    def _assert_area_rejected(self, W, H, message):
        from contextlib import redirect_stderr
        from io import StringIO
        import os
        from unittest.mock import patch

        from .support import ROOT

        cwd = os.getcwd()
        os.chdir(ROOT)
        try:
            cfg = load_config(CONF)
        finally:
            os.chdir(cwd)
        cfg.layout.tile_min = cfg.layout.tile_max = 6
        err = StringIO()
        with patch.object(run_mode, "work_area", return_value=(W, H, 0, 0)), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                run_mode.run(cfg, dry_run=True, verbose=False, seed=1)
        self.assertEqual(caught.exception.code, 3)
        self.assertIn(message, err.getvalue())


if __name__ == "__main__":
    unittest.main()
