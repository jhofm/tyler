"""Unit tests for layout plugins and the rect contract they must satisfy
(docs/tyler-spec.md §10, §13.4).

No processes, no screen: the pack layout is exercised with synthetic work areas.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.config import Config, LayoutConfig, RendererConfig, ScanConfig
from src.layouts import pack
from src.layouts.pack import Layout, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT
from src.media import MediaItem, Rect
from src.mode_run import strict_aspect_pass, validate_rects

EXIT_NOTHING = 3


def item(path, w, h):
    return MediaItem(path, w, h, f"{w}x{h}", 1.0, None)


def plan(W, H, items, cfg):
    """pack pairs rect k with item k only when items are ordered by descending
    ratio, which is what run() does (§10.5); it returns plain tuples."""
    ordered = sorted(items, key=lambda i: (i.width / i.height, i.path), reverse=True)
    return [Rect(*r) for r in Layout().plan(W, H, ordered, cfg)]


def cfg(min_cell=60, tile_min=6, tile_max=15):
    return Config(
        media_paths=["media"],
        renderers=[RendererConfig("mpv-video", {"file-extensions": set("mp4")})],
        layout=LayoutConfig("pack", min_cell, tile_min, tile_max),
        scan=ScanConfig("cache", 50, set(), 1),
    )


def overlaps(a, b):
    return a.x < b.x + b.w and b.x < a.x + a.w and a.y < b.y + b.h and b.y < a.y + a.h


class TestPackLayout(unittest.TestCase):
    ITEMS = [item(f"{n}.mp4", w, h) for n, (w, h) in enumerate(
        [(1920, 1080), (1920, 1080), (1000, 1000), (1600, 1200), (720, 1280), (1280, 720)])]

    def test_returns_one_rect_per_item(self):
        self.assertEqual(len(plan(1920, 1080, self.ITEMS, cfg())), len(self.ITEMS))

    def test_rects_fill_the_area_without_overlapping(self):
        W, H = 1920, 1080
        rects = plan(W, H, self.ITEMS, cfg())
        for r in rects:
            self.assertGreaterEqual(r.x, 0)
            self.assertGreaterEqual(r.y, 0)
            self.assertLessEqual(r.x + r.w, W)
            self.assertLessEqual(r.y + r.h, H)
        for i, a in enumerate(rects):
            for b in rects[i + 1:]:
                self.assertFalse(overlaps(a, b), f"{a} overlaps {b}")

    def test_rect_ratio_stays_within_2_percent_of_its_media(self):
        ordered = sorted(self.ITEMS, key=lambda i: (i.width / i.height, i.path), reverse=True)
        for rect, media in zip(plan(1920, 1080, self.ITEMS, cfg()), ordered):
            want = media.width / media.height
            self.assertLessEqual(abs(rect.w / rect.h - want) / want, 0.02)

    def test_min_cell_is_respected_where_the_area_allows_it(self):
        for r in plan(1920, 1080, self.ITEMS, cfg(min_cell=120)):
            self.assertGreaterEqual(min(r.w, r.h), 120)

    def test_rects_never_fall_below_the_windows_window_minimum(self):
        for r in plan(3440, 1392, self.ITEMS, cfg(min_cell=10)):
            self.assertGreaterEqual(r.w, MIN_WINDOW_WIDTH)
            self.assertGreaterEqual(r.h, MIN_WINDOW_HEIGHT)

    def test_same_input_gives_the_same_layout(self):
        self.assertEqual(plan(3440, 1392, self.ITEMS, cfg()),
                         plan(3440, 1392, list(reversed(self.ITEMS)), cfg()))

    def test_impossible_packing_raises(self):
        # 20 tiles need 20 x 136 x 39 = 106,560 px, more than the 300x200 area:
        # no partition can satisfy the window floors.
        with self.assertRaises(ValueError):
            Layout().plan(300, 200, [item("a.mp4", 1600, 900)] * 20, cfg())

    def test_a_floor_width_letterbox_is_packed_not_rejected(self):
        # A 136x1090 item on a 1920x1080 area: the width that fills the height
        # exactly is 134 px, below the 136 px window minimum, so pack widens the
        # column to the floor and shaves the height back to the work area
        # (136x1080, 0.93 % deviation) instead of declaring it infeasible (§10.5).
        media = [item("tall.png", 136, 1090)]
        rects = plan(1920, 1080, media, cfg())
        self.assertEqual(len(rects), 1)
        rect = rects[0]
        self.assertEqual((rect.w, rect.h), (136, 1080))
        self.assertLessEqual(abs(rect.w / rect.h - 136 / 1090) / (136 / 1090), 0.02)
        self.assertEqual(validate_rects(rects, 1920, 1080, 1), rects)


class TestAspectCorrection(unittest.TestCase):
    """strict_aspect_pass (§10) replaces a sampled item with pool media whose ratio
    matches the rect exactly. Placements are counted, not just paths: a file another
    tile still holds is never drawn, so the pass never adds a second placement of a
    file that is already on screen (§10.4 repeats can put one file in several rects;
    the pass only trades placements)."""

    def test_replaces_with_an_exact_ratio_match(self):
        rects = [Rect(0, 0, 1000, 500)]
        chosen = [item("wrong.png", 1000, 700)]
        pool = chosen + [item("right.png", 800, 400), item("square.png", 500, 500)]
        strict_aspect_pass(rects, chosen, pool)
        self.assertEqual(chosen[0].path, "right.png")

    def test_keeps_the_item_when_nothing_in_the_pool_matches(self):
        rects = [Rect(0, 0, 1000, 500)]
        chosen = [item("wrong.png", 1000, 700)]
        pool = chosen + [item("square.png", 500, 500)]
        strict_aspect_pass(rects, chosen, pool)
        self.assertEqual(chosen[0].path, "wrong.png")

    def test_never_places_one_file_in_two_rects(self):
        rects = [Rect(0, 0, 1000, 500), Rect(1000, 0, 1000, 500)]
        chosen = [item("a.png", 1000, 700), item("b.png", 1000, 700)]
        pool = chosen + [item("c.png", 800, 400)]
        strict_aspect_pass(rects, chosen, pool)
        self.assertEqual(len({i.path for i in chosen}), 2)

    def test_a_file_still_held_by_another_tile_stays_used(self):
        """A repeated tileset (§10.4) can hold one file in two rects; the pass
        counts placements, so rect 2 is not given `a` - rect 1 still holds it -
        even though `a` matches rect 2 exactly."""
        rects = [Rect(0, 0, 200, 100), Rect(200, 0, 160, 90), Rect(360, 0, 160, 90)]
        a = item("a.png", 1600, 900)     # 16:9 - matches rects 1 and 2, not 0
        f = item("f.png", 200, 100)      # 2:1  - matches rect 0
        h = item("h.png", 400, 300)      # 4:3  - matches none
        chosen = [a, a, h]
        strict_aspect_pass(rects, chosen, [a, f, h])
        self.assertEqual([i.path for i in chosen], ["f.png", "a.png", "h.png"])


class TestRectContract(unittest.TestCase):
    """validate_rects is what a layout plugin's output is held to (§13.4)."""

    def _run(self, rects, W=1000, H=1000, n=2):
        return validate_rects(rects, W, H, n)

    def test_accepts_rect_objects_and_tuples(self):
        self.assertEqual(self._run([Rect(0, 0, 500, 1000), (500, 0, 500, 1000)]),
                         [Rect(0, 0, 500, 1000), Rect(500, 0, 500, 1000)])

    def test_rejects_wrong_count(self):
        with self.assertRaises(SystemExit) as e:
            self._run([(0, 0, 500, 1000)], n=2)
        self.assertEqual(e.exception.code, EXIT_NOTHING)

    def test_rejects_malformed_rects(self):
        for bad in ((0, 0, 500), "notarect", [(0, 0, 500)]):
            with self.assertRaises(SystemExit) as e:
                self._run(bad, n=1)
            self.assertEqual(e.exception.code, EXIT_NOTHING)

    def test_rejects_non_integer_rects(self):
        with self.assertRaises(SystemExit) as e:
            self._run([(0, 0, 500.5, 1000)])
        self.assertEqual(e.exception.code, EXIT_NOTHING)

    def test_rejects_out_of_area_rects(self):
        with self.assertRaises(SystemExit) as e:
            self._run([(900, 0, 200, 1000), (0, 0, 500, 1000)])
        self.assertEqual(e.exception.code, EXIT_NOTHING)

    def test_rejects_overlapping_rects(self):
        with self.assertRaises(SystemExit) as e:
            self._run([(0, 0, 500, 1000), (400, 0, 500, 1000)])
        self.assertEqual(e.exception.code, EXIT_NOTHING)

    def test_rejects_rects_below_the_window_minimum(self):
        with self.assertRaises(SystemExit) as e:
            self._run([(0, 0, 130, 400), (130, 0, 870, 400)], n=2)
        self.assertEqual(e.exception.code, EXIT_NOTHING)


class TestExactColumnFit(unittest.TestCase):
    """A column may claim deviation 0 only when no height was rounded (§10.5).

    `pack._column` takes reduced ratios, as `Layout.plan` supplies them.
    """

    GROUPS = [(3, 1), (3, 2), (2, 1), (3, 1), (5, 3), (7, 4), (16, 9), (4, 3), (1, 1)]

    def test_a_column_claiming_zero_deviation_is_exact(self):
        for H in (200, 480, 720, 1080, 1440):
            for i in range(len(self.GROUPS)):
                for j in range(i + 1, len(self.GROUPS) + 1):
                    group = tuple(self.GROUPS[i:j])
                    col = pack._column(group, H, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, H)
                    if col is None:
                        continue
                    w, used, dev, _minside, hs = col
                    if dev == 0.0:
                        for (a, b), h in zip(group, hs):
                            self.assertEqual(w * b, a * h,
                                            f"{group} at H={H}: {w}x{h} is not {a}:{b}")
                        self.assertLessEqual(used, H)

    def test_a_stack_rounded_down_is_scored_by_its_real_deviation(self):
        # 200 px of height cannot split into 3:1 and 3:2 exactly: 200 is not a
        # multiple of 3, so the exact pass must not report deviation 0.
        w, used, dev, _minside, hs = pack._column(((3, 1), (3, 2)), 200, 136, 39, 200)
        self.assertEqual((w, used, hs), (200, 200, [67, 133]))
        self.assertGreater(dev, 0.0)
        self.assertLessEqual(dev, 0.02)

    def test_a_column_does_not_take_width_later_columns_need(self):
        # 300x110 with one 3:1 and one 2:1 tile: the 3:1 column alone would fit
        # 300 px wide, leaving nothing for the second tile, and the mirrored
        # family has only 110 px of width. Reserving the width floor for the
        # column that follows makes the packing feasible (§10.5).
        rects = plan(300, 110, [item("a.mp4", 1920, 640), item("b.mp4", 1920, 960)], cfg())
        self.assertEqual(len(rects), 2)
        for r in rects:
            self.assertLessEqual(r.x + r.w, 300)
            self.assertLessEqual(r.y + r.h, 110)
            self.assertGreaterEqual(r.w, MIN_WINDOW_WIDTH)
            self.assertGreaterEqual(r.h, MIN_WINDOW_HEIGHT)

    def test_an_exact_multiple_still_fills_the_column(self):
        # 960 is a multiple of 16, so two 16:9 tiles stack to exactly 1080.
        w, used, dev, _minside, hs = pack._column(((16, 9), (16, 9)), 1080, 136, 39, 1080)
        self.assertEqual((w, used, hs, dev), (960, 1080, [540, 540], 0.0))


class TestAspectAwareReservation(unittest.TestCase):
    """A column reserves the narrowest within-budget width of later columns (§10.5).

    Reserving only the width floor leaves later columns over budget whenever an
    earlier column's exact-fit width sits far above the floor.
    """

    def test_the_narrowest_within_budget_width_is_reserved(self):
        # 4:1 at H=77 needs 153 px to stay within 2 % (136 px leaves 12.82 %);
        # 8:1 needs 306. 16:9 at 1080 is within budget at the floor itself.
        # 29 stacked 1:1 tiles need 29*39 = 1131 px > 1080: no width fits the
        # budget, so the floor is the best reservation possible.
        self.assertEqual(pack._reserve_width(((4, 1),), 77, 136, 39), 153)
        self.assertEqual(pack._reserve_width(((8, 1),), 77, 136, 39), 306)
        self.assertEqual(pack._reserve_width(((16, 9),), 1080, 136, 60), 136)
        self.assertEqual(pack._reserve_width(((1, 1),) * 29, 1080, 136, 60), 136)

    def test_the_reported_460x77_case_fits_the_ratio_budget(self):
        # 460x77 with one 8:1 and one 4:1 tile and a 39 px floor: the old
        # floor-only reservation gave 324x40 + 136x39, a 12.82 % deviation on
        # the narrow tile. With the aspect-aware reservation both tiles land
        # within the 2 % budget.
        items = [item("wide.mp4", 1600, 200), item("narrow.mp4", 1200, 300)]
        rects = plan(460, 77, items, cfg(min_cell=39))
        self.assertEqual(len(rects), 2)
        for r, it in zip(rects, items):   # plan pairs rect k with item k
            dev = abs(r.w / r.h - it.width / it.height) / (it.width / it.height)
            self.assertLessEqual(dev, pack.DEV_LIMIT)
            self.assertGreaterEqual(r.w, MIN_WINDOW_WIDTH)
            self.assertGreaterEqual(r.h, MIN_WINDOW_HEIGHT)
            self.assertLessEqual(r.x + r.w, 460)
            self.assertLessEqual(r.y + r.h, 77)

    def test_the_reservation_cache_is_bounded_like_the_column_cache(self):
        # Repeated SPACE relayouts (§12d) draw fresh group combinations from
        # the media pool; an unbounded cache would retain every ratio tuple
        # ever seen for the life of the run. Feed it more distinct keys than
        # the bound and prove old entries are evicted, not kept.
        info = pack._reserve_width.cache_info()
        self.assertIsNotNone(info.maxsize, "the reservation cache is unbounded")
        self.assertEqual(info.maxsize, pack._column.cache_info().maxsize,
                         "the reservation cache is not bounded like _column's")
        limit = info.maxsize
        self.addCleanup(pack._reserve_width.cache_clear)
        self.addCleanup(pack._column.cache_clear)
        # A huge width floor makes the width scan empty, so every call is
        # cheap and the distinct keys cost nothing to compute.
        for h in range(limit + 256):
            pack._reserve_width(((2, 1),) * 2, h, 10 ** 6, 39)
        info = pack._reserve_width.cache_info()
        # limit + 256 distinct keys went in: a bounded cache evicts down to
        # the limit, an unbounded one keeps every tuple (currsize > limit).
        self.assertLessEqual(info.currsize, limit,
                             "the reservation cache grew past its bound")


class TestFloorWidenedShave(unittest.TestCase):
    """A floor-widened column gives its whole excess back, round-robin (§10.5).

    The shave must not be capped at one pixel per tile: a column whose excess
    exceeds the tile count still fits the deviation budget and must not be
    rejected. These call `pack._column` directly, because the mirrored row
    family can mask the defect at `Layout.plan` level.
    """

    def test_widened_column_shaves_its_full_excess(self):
        # 136x1090: the exact-fit width (134 px) is below the 136 px floor, so
        # the column widens and owes 10 px of height back. One pixel per tile
        # could only remove 1; the full excess must be distributed, and
        # 136x1080 is 0.93 % off 136x1090 — inside the 2 % budget.
        col = pack._column(((68, 545),), 1080, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, 136)
        self.assertIsNotNone(col)
        w, used, dev, _minside, hs = col
        self.assertEqual((w, used, hs), (136, 1080, [1080]))
        self.assertLessEqual(dev, 0.02)

    def test_widened_column_spreads_the_excess_over_several_tiles(self):
        # Two 1:4 tiles: the exact-fit width (135 px) is below the floor, so the
        # column widens to 136 and the ideal 2x544 stack owes 8 px back — 4 px
        # per tile, more than the one pixel per tile a capped shave allows.
        col = pack._column(((1, 4), (1, 4)), 1080, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, 136)
        self.assertIsNotNone(col)
        w, used, dev, _minside, hs = col
        self.assertEqual((w, used, hs), (136, 1080, [540, 540]))
        self.assertLessEqual(dev, 0.02)

    def test_two_tall_items_in_a_floor_widened_column(self):
        # The row-layout case of the same defect: two 136x545 items in a
        # 1080 px column. The exact-fit width (134 px) is below the 136 px
        # floor, so the column widens and owes 10 px back — 5 px per tile,
        # more than the one pixel per tile a capped shave allows. 136x540 is
        # 0.93 % off 136x545 — inside the 2 % budget. Called directly, so no
        # row-family fallback can mask the result.
        col = pack._column(((136, 545), (136, 545)), 1080, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, 136)
        self.assertIsNotNone(col)
        w, used, dev, _minside, hs = col
        self.assertEqual((w, used, hs), (136, 1080, [540, 540]))
        self.assertLessEqual(dev, 0.02)

    def test_excess_beyond_floor_room_is_still_rejected(self):
        # 29 square tiles need at least 29 * 39 = 1131 px of a 1080 px column:
        # the shaveable room above the floor is smaller than the excess, so no
        # distribution fits and the column is genuinely infeasible (the caller
        # falls back to another family or raises).
        col = pack._column(((1, 1),) * 29, 1080, MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, 136)
        self.assertIsNone(col)


class TestRowDeviationInOriginalCoordinates(unittest.TestCase):
    """§10.5's budget is measured on the displayed ratio. The row family packs
    the transposed screen, and scoring its tiles with the transposed ratio
    underestimates a too-wide tile by a factor of (1 + dev), so a row layout
    over the budget can outscore a column layout that meets it."""

    def test_an_off_spec_row_tile_loses_to_a_compliant_column(self):
        # 1024x768, pool by descending ratio. The row family's largest-area
        # packing gives the 19:60 item a 421 px column whose last tile rounds
        # to 133 px and is raised to the 136 px window floor: the real tile
        # 136x421 is 2.01 % off its ratio, while the transposed score reads
        # 1.97 % and passes the gate. Scored in original coordinates that
        # partition is over budget, the row family falls back to its compliant
        # (smaller-area) packing, and the compliant column layout wins.
        ratios = [(60, 19), (7, 5), (5, 7), (19, 60)]
        rects, family = pack._layout(1024, 768, ratios, 4, 60)
        self.assertEqual(family, "col")
        for _x, _y, w, h, (a, b) in rects:
            self.assertLessEqual(abs(w / h - a / b) / (a / b),
                                 pack.DEV_LIMIT)


if __name__ == "__main__":
    unittest.main()
