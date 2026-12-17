"""Functional suite: animated GIFs vs single-frame GIFs (docs/tyler-spec.md §9c, §13.3).

`run` is always --dry-run: nothing is launched, the renderer split is read off the
printed command lines. Fixtures: `640x480_m.gif` (one frame), `640x480_n.gif`
(20 frames, 0.8 s loop), `1280x720_n.gif` (25 frames, 1.0 s loop).
"""
import os
import shutil
import unittest

from .support import MEDIA, TCT, rel, ensure_fixtures, read_text, run_cli, write_config

from src.cache import cache_file, read_cache

CACHE = os.path.join(TCT, "gif_cache")
STILL = "640x480_m.gif"
LOOP_4x3 = "640x480_n.gif"        # 0.8 s
LOOP_16x9 = "1280x720_n.gif"      # 1.0 s


def gif_config(renderers, name="gifs.yml", extensions="[gif, png]"):
    conf = write_config(name,
        f"media-paths:\n  - {rel(MEDIA)}\n"
        f"renderers:\n{renderers}"
        "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 10\n  tile-max: 10\n"
        f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: {extensions}\n")
    shutil.rmtree(CACHE, ignore_errors=True)
    code, out = run_cli(["scan", "--config", conf])
    if code != 0:
        raise AssertionError(f"scan failed: {out}")
    return conf


BOTH = ("  - type: mpv-video\n    file-extensions: [gif]\n"
        "  - type: mpv-slideshow\n    file-extensions: [gif]\n")


@unittest.skipUnless(shutil.which("ffmpeg"), "the animated-GIF fixtures are made by ffmpeg")
class TestGifClassification(unittest.TestCase):
    def setUp(self):
        ensure_fixtures()

    def cached(self):
        return read_cache(cache_file(CACHE, MEDIA))

    def test_an_animated_gif_is_cached_with_the_length_of_one_loop(self):
        gif_config(BOTH)
        entries = self.cached()
        self.assertEqual(entries[LOOP_4x3].duration, 0.8)
        self.assertEqual(entries[LOOP_16x9].duration, 1.0)
        # A single-frame GIF reports a frame-delay duration to ffprobe; tyler must
        # not read that as a playtime, or the file would be treated as a loop.
        self.assertIsNone(entries[STILL].duration)
        self.assertIsNone(entries["1920x1080_a.png"].duration)
        self.assertIn('"0.8"', read_text(cache_file(CACHE, MEDIA)))

    def test_animated_gifs_loop_and_single_frame_gifs_slide(self):
        conf = gif_config(BOTH)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "3"])
        self.assertEqual(code, 0, out)
        commands = [line for line in out.splitlines() if "tyler-" in line]
        loops = [line for line in commands if "--loop-file=inf" in line]
        shows = [line for line in commands if "--loop-playlist=inf" in line]
        self.assertTrue(loops and shows, out)
        for gif in (LOOP_4x3, LOOP_16x9):
            self.assertTrue(any(gif in line for line in loops),
                            f"{gif} is not in a looping video tile: {out}")
            self.assertFalse(any(gif in line for line in shows),
                             f"{gif} ended up in a slideshow playlist: {out}")
        self.assertTrue(any(STILL in line for line in shows), out)
        self.assertFalse(any(STILL in line for line in loops), out)

    def test_a_gif_no_renderer_will_play_is_skipped_with_a_warning(self):
        # Only the slideshow claims gif: the animated ones are declined by it and
        # nothing else claims the extension, so they are warned away, not tiled.
        # Scanning gif only keeps the warning short enough to name every file.
        conf = gif_config("  - type: mpv-slideshow\n    file-extensions: [gif]\n",
                          extensions="[gif]")
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "1"])
        self.assertEqual(code, 0, out)
        self.assertIn("no renderer will play", out)
        for gif in (LOOP_4x3, LOOP_16x9):
            self.assertIn(gif, out)
            self.assertFalse(any(gif in line and "--loop-playlist=inf" in line
                                 for line in out.splitlines()),
                            f"{gif} was tiled anyway: {out}")

        # And the mirror case: only the video renderer claims gif, so the still is
        # skipped rather than played as a video.
        conf = gif_config("  - type: mpv-video\n    file-extensions: [gif]\n",
                          extensions="[gif]")
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "1"])
        self.assertEqual(code, 0, out)
        self.assertIn("no renderer will play", out)
        self.assertIn(STILL, out)
        self.assertFalse(any(STILL in line for line in out.splitlines()
                             if "--loop-file=inf" in line), out)

    def test_order_of_renderers_does_not_decide_the_split(self):
        # The video renderer is listed first here and last below; both must produce
        # animated loops and a still in the playlist.
        slideshow_first = ("  - type: mpv-slideshow\n    file-extensions: [gif]\n"
                          "  - type: mpv-video\n    file-extensions: [gif]\n")
        conf = gif_config(slideshow_first, name="gifs_first.yml")
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "3"])
        self.assertEqual(code, 0, out)
        self.assertTrue(any(LOOP_4x3 in line and "--loop-file=inf" in line
                            for line in out.splitlines()), out)
        self.assertTrue(any(STILL in line and "--loop-playlist=inf" in line
                            for line in out.splitlines()), out)


if __name__ == "__main__":
    unittest.main()
