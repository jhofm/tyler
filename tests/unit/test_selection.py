"""Unit tests for the tile-count draw and the selection that fills it
(docs/tyler-spec.md §10.3, §10.4): a tileset smaller than the drawn count is
filled with repeats, and no file repeats while the pool has unused items.
"""
import os
import random
import sys
import unittest
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.media import MediaItem
from src.mode_run import pick_count, select


def item(path, weight=1.0):
    return MediaItem(path, 100, 100, "1:1", weight, None)


class TestPickCount(unittest.TestCase):
    def test_the_count_is_drawn_even_when_the_pool_is_smaller(self):
        """§10.3: no clamp to the pool - tile-min 9 on one video stays 9."""
        self.assertEqual(pick_count([item("only.mp4")], 9, 9), 9)

    def test_the_count_stays_inside_the_configured_bounds(self):
        pool = [item(f"M{i}.mp4") for i in range(50)]
        for seed in range(20):
            random.seed(seed)
            n = pick_count(pool, 4, 10)
            self.assertTrue(4 <= n <= 10, f"seed {seed}: {n}")

    def test_an_empty_pool_is_exit_3(self):
        with self.assertRaises(SystemExit) as caught:
            pick_count([], 6, 6)
        self.assertEqual(caught.exception.code, 3)


class TestSelect(unittest.TestCase):
    def test_no_file_repeats_while_the_pool_has_unused_items(self):
        """§10.4: n <= len(pool) keeps the old behavior - every tile distinct."""
        pool = [item(f"M{i}.mp4") for i in range(6)]
        for seed in range(20):
            for n in (1, 3, 6):
                random.seed(seed)
                selected = select(pool, n)
                self.assertEqual(len(selected), n)
                self.assertEqual(len({i.path for i in selected}), n,
                                 f"seed {seed} n {n}: {selected}")

    def test_a_single_file_tileset_fills_every_tile_with_that_file(self):
        """§10.3/§10.4: run on one video with --tile-min 9 spawns nine of it."""
        selected = select([item("only.mp4")], 9)
        self.assertEqual(len(selected), 9)
        self.assertEqual({i.path for i in selected}, {"only.mp4"})

    def test_whole_passes_give_every_file_the_same_count(self):
        """§10.4: each exhausted-pool restart is a permutation of the pool."""
        pool = [item(f"M{i}.mp4") for i in range(3)]
        random.seed(11)
        counts = Counter(i.path for i in select(pool, 6))   # two whole passes
        self.assertEqual(set(counts), {i.path for i in pool})
        self.assertEqual(sorted(counts.values()), [2, 2, 2])

    def test_the_leftover_draws_are_the_ones_a_weight_can_move(self):
        """§10.4: n = 2*len(pool) + 1 -> one file plays three tiles, the rest
        two, and the heavy file is the likelier extra."""
        pool = [item("light.mp4", 0.1), item("heavy.mp4", 10.0)]
        heavy_extra = 0
        trials = 200
        for seed in range(trials):
            random.seed(seed)
            counts = Counter(i.path for i in select(pool, 5))
            self.assertEqual(sum(counts.values()), 5)
            self.assertEqual(set(counts), {"light.mp4", "heavy.mp4"})
            heavy_extra += counts["heavy.mp4"] > counts["light.mp4"]
        self.assertGreater(heavy_extra, trials // 2)

    def test_selection_returns_pool_items(self):
        pool = [item(f"M{i}.mp4") for i in range(4)]
        random.seed(3)
        for picked in select(pool, 7):
            self.assertIn(picked, pool)


if __name__ == "__main__":
    unittest.main()