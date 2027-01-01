"""Unit tests for the renderer plugins (docs/tyler-spec.md §11, §13).

In-process only: nothing is launched, no binary is required. Run from tests/ with
`python -m unittest`, or this file alone with `python -m unittest unit.test_renderers`.
"""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src import config
from src.config import Config, LayoutConfig, ScanConfig, RendererConfig
from src.media import MediaItem, Rect
from src.mode_run import tile_from_group
from src.renderers._mpv_base import (BASE_FLAGS, MAX_COMMAND_LENGTH, STAGE_CORNER,
                                     MpvRenderer)
from src.renderers.mpv_video import Renderer as VideoRenderer
from src.renderers.mpv_slideshow import Renderer as SlideshowRenderer

STILLS = {"png", "jpg", "jpeg", "bmp", "gif", "webp", "tif", "tiff"}


def item(path, w, h, weight=1.0):
    return MediaItem(path, w, h, f"{w}x{h}", weight, None)


def cfg(mpv_path="mpv", cache_dir="cache"):
    return Config(
        media_paths=["media"],
        renderers=[RendererConfig("mpv-video", {"file-extensions": set("mp4")})],
        layout=LayoutConfig("pack", 60, 6, 15),
        scan=ScanConfig(cache_dir, 50, set(), 1),
        mpv_path=mpv_path,
    )


class TestClaiming(unittest.TestCase):
    """`claims()` splits an extension two renderers share (docs/tyler-spec.md §13.3)."""

    def setUp(self):
        self.video = VideoRenderer()
        self.video.options = self.video.get_default_config()
        self.slides = SlideshowRenderer()
        self.slides.options = self.slides.get_default_config()

    def test_gif_is_claimed_by_both_renderers_by_default(self):
        self.assertIn("gif", self.video.get_default_config()["file-extensions"])
        self.assertIn("gif", self.slides.get_default_config()["file-extensions"])

    def test_an_animated_gif_is_video_a_single_frame_gif_is_a_slide(self):
        loop = MediaItem("a.gif", 640, 480, "4:3", 0.5, 0.8)
        still = MediaItem("b.gif", 640, 480, "4:3", 0.5, None)
        self.assertTrue(self.video.claims(loop))
        self.assertFalse(self.video.claims(still))
        self.assertFalse(self.slides.claims(loop))
        self.assertTrue(self.slides.claims(still))

    def test_the_gif_check_is_case_insensitive(self):
        self.assertTrue(self.video.claims(MediaItem("A.GIF", 640, 480, "4:3", 0.5, 1.0)))
        self.assertFalse(self.slides.claims(MediaItem("A.GIF", 640, 480, "4:3", 0.5, 1.0)))

    def test_a_legacy_zero_duration_is_a_still(self):
        # Versions before fractional durations stored an animated GIF under one
        # second as the integer 0; such a row reads as a slide until --refresh.
        zero = MediaItem("a.gif", 640, 480, "4:3", 0.5, 0.0)
        self.assertFalse(self.video.claims(zero))
        self.assertTrue(self.slides.claims(zero))

    def test_other_media_are_claimed_whatever_their_duration_is(self):
        for path, duration in (("a.mp4", 6.0), ("a.mp4", None), ("a.png", None),
                               ("a.webp", 3.0)):
            media = MediaItem(path, 800, 600, "4:3", 1.0, duration)
            self.assertTrue(self.video.claims(media), path)
            self.assertTrue(self.slides.claims(media), path)

    def test_a_declined_file_falls_to_the_next_renderer_claiming_the_extension(self):
        cfg = Config(
            media_paths=["media"],
            renderers=[RendererConfig("mpv-video", {"file-extensions": ["gif", "mp4"]}),
                       RendererConfig("mpv-slideshow", {"file-extensions": ["gif", "png"]})],
            layout=LayoutConfig("pack", 60, 6, 15),
            scan=ScanConfig("cache", 50, set(), 1),
        )
        plugins = {"mpv-video": self.video, "mpv-slideshow": self.slides}
        loop = MediaItem("a.gif", 640, 480, "4:3", 0.5, 0.8)
        still = MediaItem("b.gif", 640, 480, "4:3", 0.5, None)
        self.assertIs(config.renderer_for(cfg, loop, plugins), cfg.renderers[0])
        self.assertIs(config.renderer_for(cfg, still, plugins), cfg.renderers[1])
        # An extension no renderer claims is claimed by nobody.
        self.assertIsNone(config.renderer_for(cfg, MediaItem("a.txt", 1, 1, "1:1", 0.5, None),
                                            plugins))

    def test_without_plugins_the_check_is_the_extension_only(self):
        cfg = Config(
            media_paths=["media"],
            renderers=[RendererConfig("mpv-video", {"file-extensions": ["gif"]})],
            layout=LayoutConfig("pack", 60, 6, 15),
            scan=ScanConfig("cache", 50, set(), 1),
        )
        self.assertIs(config.renderer_for(cfg, MediaItem("a.gif", 640, 480, "4:3", 0.5, None)),
                     cfg.renderers[0])


class TestMpvBase(unittest.TestCase):
    """What every mpv renderer shares, and what a new one must provide."""

    def test_default_config_must_be_declared(self):
        with self.assertRaises(NotImplementedError):
            MpvRenderer.get_default_config()

    def test_group_default_is_one_media_per_tile(self):
        renderer = MpvRenderer()
        items = [item("a.mp4", 1920, 1080), item("b.png", 1000, 1000)]
        self.assertEqual(renderer.group(items), [[i] for i in items])

    def test_files_default_is_the_item_plus_its_slides(self):
        renderer = MpvRenderer()
        single = item("a.mp4", 1920, 1080)
        show = tile_from_group([item("big.png", 1920, 1080), item("p1.png", 1900, 1070)])
        self.assertEqual(renderer.files(single), ["a.mp4"])
        self.assertEqual(renderer.files(show), ["big.png", "p1.png"])

    def _long_slideshow_tile(self):
        group = [item(f"C:\\long\\media\\{'a' * 174}slide{i}.png", 1920, 1080)
                 for i in range(200)]
        return tile_from_group(group)

    def test_normal_commands_keep_slides_on_argv(self):
        renderer = SlideshowRenderer()
        renderer.options = SlideshowRenderer.get_default_config()
        argv = renderer.command(item("a.png", 1920, 1080), Rect(0, 0, 300, 170),
                                cfg(), "abc12345")
        self.assertFalse(any(arg.startswith("--playlist=") for arg in argv))
        self.assertLess(len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2,
                        MAX_COMMAND_LENGTH)

    def test_a_long_slideshow_command_is_replaced_by_a_playlist_file(self):
        renderer = SlideshowRenderer()
        renderer.options = SlideshowRenderer.get_default_config()
        renderer.options.update({"max-images": 10000})
        tile = self._long_slideshow_tile()
        with tempfile.TemporaryDirectory() as cache_dir:
            argv = renderer.command(tile, Rect(1, 2, 300, 170),
                                    cfg(cache_dir=cache_dir), "abc12345")
            playlist_arg = next((arg for arg in argv if arg.startswith("--playlist=")), None)
            self.assertIsNotNone(playlist_arg, argv)
            self.assertTrue(all(arg.startswith("--") for arg in argv[1:]))
            self.assertLess(len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2,
                            MAX_COMMAND_LENGTH)
            self.assertIn(f"temp_playlist_{os.getpid()}_1_2_abc12345.m3u", playlist_arg)

    def test_command_exactly_at_create_process_limit_is_split(self):
        renderer = MpvRenderer()
        rect = Rect(0, 0, 100, 100)
        base = renderer._base_command(item("short.png", 1, 1), rect, cfg(), "abc12345")
        base_len = len(subprocess.list2cmdline(base).encode("utf-16-le")) // 2
        exact_path = "x" * (MAX_COMMAND_LENGTH - base_len - 1)
        self.assertEqual(
            len(subprocess.list2cmdline(base + [exact_path]).encode("utf-16-le")) // 2,
            MAX_COMMAND_LENGTH,
        )
        argv = renderer.command(item(exact_path, 1, 1), rect, cfg(), "abc12345")
        self.assertTrue(any(arg.startswith("--playlist=") for arg in argv))

    def test_one_under_create_process_limit_keeps_positional_files(self):
        renderer = MpvRenderer()
        rect = Rect(0, 0, 100, 100)
        base = renderer._base_command(item("short.png", 1, 1), rect, cfg(), "abc12345")
        base_len = len(subprocess.list2cmdline(base).encode("utf-16-le")) // 2
        fit_path = "x" * (MAX_COMMAND_LENGTH - base_len - 2)
        argv = renderer.command(item(fit_path, 1, 1), rect, cfg(), "abc12345")
        self.assertFalse(any(arg.startswith("--playlist=") for arg in argv))
        self.assertEqual(argv[-1], fit_path)

    def test_launch_failure_after_playlist_is_written_removes_it(self):
        renderer = MpvRenderer()
        tile = self._long_slideshow_tile()
        with tempfile.TemporaryDirectory() as cache_dir:
            rect = Rect(3, 4, 300, 170)
            path = renderer._playlist_path(rect, cfg(cache_dir=cache_dir), "abc12345")
            original_popen = subprocess.Popen
            try:
                def failing_popen(*args, **kwargs):
                    self.assertIn(f"--playlist={path}", args[0])
                    with open(path, encoding="utf-8") as playlist:
                        self.assertEqual(playlist.read().splitlines(), renderer.files(tile))
                    raise OSError("simulated CreateProcess failure")
                subprocess.Popen = failing_popen
                with self.assertRaisesRegex(OSError, "simulated CreateProcess failure"):
                    renderer.launch(tile, rect, cfg(cache_dir=cache_dir), "abc12345")
            finally:
                subprocess.Popen = original_popen
            self.assertFalse(os.path.exists(path))

    def test_temp_playlist_is_removed_when_the_tile_terminates(self):
        renderer = MpvRenderer()
        with tempfile.TemporaryDirectory() as cache_dir:
            path = renderer._playlist_path(Rect(10, 11, 300, 170),
                                           cfg(cache_dir=cache_dir), "abc12345")
            renderer._write_playlist(["a.png", "b.png"], path)
            self.assertTrue(os.path.isfile(path))

            class DeadProc:
                def __init__(self, playlist):
                    self.poll_value = 0
                    self.tyler_playlist = playlist

                def poll(self):
                    return self.poll_value

            renderer.terminate(DeadProc(path))
            self.assertFalse(os.path.exists(path))

    def test_command_carries_geometry_and_title(self):
        renderer = MpvRenderer()
        argv = renderer.command(item("a.mp4", 1920, 1080), Rect(10, 20, 300, 200),
                                cfg(), "abc12345")
        self.assertEqual(argv[0], "mpv")
        self.assertIn("--geometry=300x200+10+20", argv)
        self.assertIn("--title=tyler-10x20", argv)
        self.assertIn(f"--input-ipc-server=tyler-{os.getpid()}-abc12345", argv)
        for flag in BASE_FLAGS:
            self.assertIn(flag, argv)
        self.assertEqual(argv[-1], "a.mp4")

    def test_a_staged_command_launches_off_screen_at_the_real_size(self):
        """§12d: a relayout tile launches at the staging corner so its window
        is never visible above the old layout; the size stays the real one -
        Windows silently enlarges windows below the tile floor, and the move
        that reveals the window must not resize it."""
        renderer = MpvRenderer()
        argv = renderer.command(item("a.mp4", 1920, 1080), Rect(10, 20, 300, 200),
                                cfg(), "abc12345", staged=True)
        self.assertIn(f"--geometry=300x200+{STAGE_CORNER}+{STAGE_CORNER}", argv)
        self.assertNotIn("--geometry=300x200+10+20", argv)


class TestVideoRenderer(unittest.TestCase):
    def test_claims_video_plus_animated_gifs(self):
        exts = set(VideoRenderer.get_default_config()["file-extensions"])
        self.assertTrue(exts)
        # GIF is the one still extension the video renderer claims, and only
        # animated files of that extension pass `claims()` (§13.3).
        self.assertFalse(exts & (STILLS - {"gif"}))
        self.assertIn("gif", exts)

    def test_loops_one_file_and_starts_at_a_drawn_offset(self):
        """§11: every tile draws its own start offset in [0, 90] %, so two
        tiles do not open on the same frame - and the draw is the per-tile
        command, not one offset shared by the renderer."""
        renderer = VideoRenderer()
        drawn = []
        for _ in range(20):
            argv = renderer.command(item("clip.mp4", 1920, 1080),
                                    Rect(0, 0, 640, 360), cfg(), "abc12345")
            self.assertIn("--loop-file=inf", argv)
            starts = [a for a in argv if a.startswith("--start=")]
            self.assertEqual(len(starts), 1, f"no --start in {argv}")
            pct = starts[0][len("--start="):-1]
            self.assertTrue(pct.isdigit(), f"--start={starts[0]} is not a percent")
            self.assertTrue(0 <= int(pct) <= 90, f"start {pct}% outside [0, 90]")
            drawn.append(pct)
            self.assertEqual([a for a in argv[1:] if not a.startswith("--")],
                             ["clip.mp4"])
        self.assertGreater(len(set(drawn)), 1,
                           "20 draws all landed on one offset - not random")

    def test_no_extra_slideshow_flags(self):
        argv = VideoRenderer().command(item("clip.mp4", 1920, 1080), Rect(0, 0, 640, 360),
                                       cfg(), "abc12345")
        self.assertNotIn("--loop-playlist=inf", argv)


class TestSlideshowRenderer(unittest.TestCase):
    def setUp(self):
        self.renderer = SlideshowRenderer()
        self.renderer.options = SlideshowRenderer.get_default_config()

    def test_declared_keys_and_defaults(self):
        options = SlideshowRenderer.get_default_config()
        self.assertEqual(options["slide-duration"], 1.0)
        self.assertEqual(options["min-images"], 1)
        self.assertEqual(options["max-images"], 100)
        self.assertTrue(set(options["file-extensions"]) & STILLS)

    def test_rejects_unusable_options(self):
        cases = [
            {"slide-duration": 0},
            {"slide-duration": "yes"},
            {"slide-duration": float("inf")},
            {"slide-duration": float("nan")},
            {"min-images": 0},
            {"min-images": 9, "max-images": 4},
            {"max-images": 0},
        ]
        for override in cases:
            options = dict(SlideshowRenderer.get_default_config())
            options.update(override)
            with self.assertRaises(ValueError):
                self.renderer.validate(options)

    def test_accepts_sane_overrides(self):
        options = dict(SlideshowRenderer.get_default_config())
        options.update({"slide-duration": 0.5, "min-images": 2, "max-images": 4})
        self.renderer.validate(options)

    def test_large_max_images_is_allowed(self):
        options = dict(SlideshowRenderer.get_default_config())
        options.update({"max-images": 100000})
        self.renderer.validate(options)

    def _group(self, items, overrides=None):
        options = dict(SlideshowRenderer.get_default_config())
        options.update(overrides or {})
        self.renderer.options = options
        return self.renderer.group(items)

    def test_near_ratios_merge_and_far_ratios_split(self):
        same = [item(f"p{i}.png", 1920, 1080) for i in range(5)]
        near = item("near.png", 1919, 1076)          # 0.21 % off 16:9
        far = item("far.png", 1900, 1000)           # 6.7 % off 16:9
        groups = self._group(same + [near, far], {"min-images": 2, "max-images": 4})
        self.assertEqual([len(g) for g in groups], [4, 2])
        self.assertTrue(all(i is not far for g in groups for i in g))

    def test_groups_smaller_than_min_images_are_dropped(self):
        self.assertEqual(self._group([item("single.png", 2560, 1080)], {"min-images": 2}), [])

    def test_chunk_size_never_exceeds_max_images(self):
        many = [item(f"p{i}.png", 1920, 1080) for i in range(10)]
        self.assertEqual([len(g) for g in self._group(many, {"max-images": 4})], [4, 4, 2])

    def test_no_media_appears_in_two_groups(self):
        many = [item(f"p{i}.png", 1920, 1080) for i in range(9)]
        groups = self._group(many, {"max-images": 4})
        paths = [i.path for g in groups for i in g]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len(paths), len(many))

    def test_grouping_is_deterministic(self):
        many = [item(f"p{i}.png", 1920, 1080) for i in range(7)]
        first = [[i.path for i in g] for g in self._group(many, {"max-images": 3})]
        second = [[i.path for i in g]
                  for g in self._group(list(reversed(many)), {"max-images": 3})]
        self.assertEqual(first, second)

    def test_tile_geometry_comes_from_the_biggest_slide(self):
        group = [item("small.png", 1000, 562), item("big.png", 1920, 1080), item("mid.png", 1600, 900)]
        tile = tile_from_group(group)
        self.assertEqual((tile.width, tile.height), (1920, 1080))
        self.assertEqual(tile.path, "big.png")
        self.assertEqual(set(tile.slides), {"small.png", "mid.png"})

    def test_playlist_loops_and_times_each_slide(self):
        self.renderer.options.update({"slide-duration": 0.5})
        argv = self.renderer.extra_flags()
        self.assertIn("--loop-playlist=inf", argv)
        self.assertIn("--image-display-duration=0.5", argv)
        self.assertNotIn("--loop-file=inf", argv)


if __name__ == "__main__":
    unittest.main()
