"""Functional suite: the slideshow renderer through the CLI (docs/tyler-spec.md §11, §13.2).

Nothing is launched: run is always --dry-run, and the printed command lines are
checked against the configured slide count and duration.
"""
import os
import shlex
import shutil
import unittest

from .support import MEDIA, TCT, rel, ensure_fixtures, run_cli, write_config

CACHE = os.path.join(TCT, "slides_cli_cache")


def slides_config(renderer_options=""):
    return write_config(
        "slides.yml",
        f"media-paths:\n  - {rel(MEDIA)}\n"
        "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png, gif]\n"
        f"{renderer_options}"
        "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 3\n  tile-max: 4\n"
        f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif]\n",
    )


def scan(conf):
    shutil.rmtree(CACHE, ignore_errors=True)
    code, out = run_cli(["scan", "--config", conf])
    if code != 0:
        raise AssertionError(f"scan failed: {out}")


def check_slideshow_tiles(out) -> int:
    """Every slideshow tile's command line lists exactly its declared slides;
    returns the number of slideshow tiles checked.

    shlex.split(posix=False) keeps the quoting Windows uses — an argument with a
    space stays one token (§11) — wrapped in quotes, so the extension check
    strips them first; otherwise slide paths under a spaced directory are
    skipped and the declared count silently undercounts.
    """
    lines = out.splitlines()
    checked = 0
    for i, line in enumerate(lines):
        if line.startswith("tile ") and "slideshow of" in line:
            declared = int(line.split("slideshow of ")[1].split()[0])
            argv = shlex.split(lines[i + 1].strip(), posix=False)
            slides = [a for a in argv[1:]
                      if a.strip('"').lower().endswith((".png", ".gif"))]
            if len(slides) != declared:
                raise AssertionError(
                    f"declared {declared} slides, the command line lists "
                    f"{len(slides)}: {line}")
            if "--loop-playlist=inf" not in argv:
                raise AssertionError(f"no --loop-playlist=inf: {line}")
            if "--loop-file=inf" in argv:
                raise AssertionError(f"--loop-file=inf on a slideshow: {line}")
            checked += 1
    return checked


class TestSlideshowCli(unittest.TestCase):
    def setUp(self):
        ensure_fixtures()

    def test_a_slide_is_one_playlist_entry(self):
        conf = slides_config()
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "42"])
        self.assertEqual(code, 0, out)
        self.assertGreater(check_slideshow_tiles(out), 0, out)

    def test_a_path_with_spaces_is_one_argument_in_the_dry_run(self):
        """§11: --dry-run prints the exact Windows command line, not a loose
        whitespace join — a path containing a space must survive as one token."""
        media = os.path.join(TCT, "spaced media")
        cache = os.path.join(TCT, "spaced_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"),
                    os.path.join(media, "one two.png"))
        conf = write_config("spaced.yml",
            f"media-paths:\n  - {rel(media)}\n"
            "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 2\n  tile-max: 2\n"
            f"scan:\n  cache-dir: {rel(cache)}\n  max-depth: 50\n  file-extensions: [png]\n")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "5",
                            "--tile-min", "2", "--tile-max", "2"])
        self.assertEqual(code, 0, out)
        line = next(l for l in out.splitlines() if "--geometry=" in l)
        argv = shlex.split(line.strip(), posix=False)
        wanted = os.path.join(media, "one two.png")
        self.assertTrue(any(token.strip('"') == wanted for token in argv),
                        f"the media path with a space was split: {argv}")
        self.assertTrue(any(token.startswith("--geometry=") for token in argv),
                        f"the geometry flag was not a single token: {argv}")

    def test_declared_vs_slides_counts_paths_in_a_spaced_directory(self):
        """Regression: posix=False keeps the wrapping quotes of spaced arguments,
        so an extension check that does not strip them skips slide paths under a
        directory with a space and the declared-vs-slides check undercounts."""
        media = os.path.join(TCT, "slides with space")
        cache = os.path.join(TCT, "slides_spaced_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        for name in ("one two.png", "three four.png"):
            shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"),
                        os.path.join(media, name))
        conf = write_config("spaced_slides.yml",
            f"media-paths:\n  - {rel(media)}\n"
            "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 2\n  tile-max: 2\n"
            f"scan:\n  cache-dir: {rel(cache)}\n  max-depth: 50\n  file-extensions: [png]\n")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "42"])
        self.assertEqual(code, 0, out)
        self.assertGreater(check_slideshow_tiles(out), 0, out)

    def test_slide_duration_reaches_the_command_line(self):
        conf = slides_config("    slide-duration: 0.5\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "7"])
        self.assertEqual(code, 0, out)
        self.assertIn("--image-display-duration=0.5", out)

    def test_bad_slide_options_exit_2(self):
        for options in ("    slide-duration: 0\n", "    slide-duration: .inf\n",
                        "    slide-duration: .nan\n", "    min-images: 0\n",
                        "    max-images: 0\n", "    min-images: 5\n    max-images: 3\n"):
            code, out = run_cli(["run", "--config", slides_config(options), "--dry-run"])
            self.assertEqual(code, 2, f"{options!r}: exit {code} :: {out}")

    def test_max_images_is_not_capped_at_the_command_line_limit(self):
        conf = slides_config("    max-images: 4000\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "7"])
        self.assertEqual(code, 0, out)

    def test_min_images_can_empty_the_pool(self):
        conf = slides_config("    min-images: 100\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "1"])
        self.assertEqual(code, 3)
        self.assertIn("nothing to place", out)

    def test_no_cli_flag_overrides_renderer_options(self):
        code, out = run_cli(["run", "--config", slides_config(), "--dry-run",
                            "--slide-duration", "2"])
        self.assertEqual(code, 1)
        self.assertIn("unrecognized", out)

    def test_two_renderers_split_the_media_between_them(self):
        # tile-min above the pool size places every tile (the excess repeats media,
        # §10.4), so the split between the two renderers is observable rather than
        # a sampling luck.
        conf = write_config("both.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 40\n  tile-max: 40\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "5"])
        self.assertEqual(code, 0, out)
        # rstrip('"'): a spaced path is quoted in the dry-run line, so the raw
        # line ends with `.png"` — strip the quotes before the extension check.
        commands = [l for l in out.splitlines()
                    if "mpv" in l and l.strip().rstrip('"').endswith((".png", ".mp4"))]
        video = [l for l in commands if "--loop-file=inf" in l]
        slides = [l for l in commands if "--loop-playlist=inf" in l]
        self.assertTrue(video and slides, out)
        self.assertTrue(all(".mp4" in l for l in video), out)
        self.assertTrue(all(".png" in l for l in slides), out)

    def test_only_limits_tiles_to_one_renderer(self):
        # two renderers in the config; --only keeps one of them, so every tile
        # command is built by the renderer that is left.
        conf = write_config("only.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 3\n  tile-max: 4\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, mp4]\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "5",
                            "--only", "mpv-video"])
        self.assertEqual(code, 0, out)
        commands = [l for l in out.splitlines() if "--loop" in l]
        self.assertTrue(commands, out)
        self.assertTrue(all("--loop-file=inf" in l for l in commands), out)
        self.assertFalse(any("--loop-playlist=inf" in l for l in commands), out)

        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "5",
                            "--only", "mpv-slideshow"])
        self.assertEqual(code, 0, out)
        commands = [l for l in out.splitlines() if "--loop" in l]
        self.assertTrue(commands, out)
        self.assertTrue(all("--loop-playlist=inf" in l for l in commands), out)
        self.assertFalse(any("--loop-file=inf" in l for l in commands), out)

    def test_only_accepts_repeated_names_and_underscore_spelling(self):
        # tile-min above the pool size places every tile (the excess repeats media,
        # §10.4), so both loop flags are observable rather than a sampling luck.
        conf = write_config("onlyboth.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 40\n  tile-max: 40\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, mp4]\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "5",
                            "--only", "mpv_video", "--only", "mpv-slideshow"])
        self.assertEqual(code, 0, out)
        self.assertIn("--loop-file=inf", out)
        self.assertIn("--loop-playlist=inf", out)

    def test_media_no_renderer_claims_is_skipped_with_a_warning(self):
        conf = write_config("gap.yml",
            f"media-paths:\n  - {rel(os.path.join(MEDIA, 'sub'))}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 3\n  tile-max: 3\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 3\n  file-extensions: [png, mp4]\n")
        scan(conf)
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "4"])
        self.assertEqual(code, 0, out)
        self.assertIn("no renderer will play", out)
        self.assertIn("640x360_h.png", out)


if __name__ == "__main__":
    unittest.main()
