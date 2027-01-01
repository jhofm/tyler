"""Functional suite: the CLI surface (docs/tyler-spec.md §4, §5, §6).

Each test launches tyler.py as a subprocess and asserts on its exit code or output.
Run from tests/ with `python -m unittest`.
"""
import os
import re
import shutil
import unittest
import yaml

from .support import (MEDIA, ROOT, TCT, TESTS, rel, ensure_fixtures, read_text, read_yaml,
                      run_cli, write_config)

from src import config
from src.cache import cache_file, read_cache

CACHE = os.path.join(TCT, "cli_cache")
BASE = (f"media-paths:\n  - {rel(MEDIA)}\n"
        "renderers:\n  - type: mpv-video\n    file-extensions: [png, mp4]\n"
        "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
        f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, mp4]\n")
EMPTY_BIN = os.path.join(TCT, "emptybin")
FAKE_HOME = os.path.join(TCT, "fakehome")
DEFAULT_YML = os.path.join(FAKE_HOME, ".tyler", "config.yml")
HOME_ENV = dict(os.environ, USERPROFILE=FAKE_HOME, HOME=FAKE_HOME)


def setUpModule():
    ensure_fixtures()
    run_cli(["scan", "--config", write_config("ok.yml", BASE)])


class TestExitCodes(unittest.TestCase):
    """The exit-code matrix from spec §5."""

    CASES = [
        (["scan", "--config", write_config("nokey.yml", "tile-min: 6")], 2),
        (["scan", "--config", write_config("emptypaths.yml", "media-paths: []")], 2),
        (["run", "--config", write_config("bad.yml", "media-paths: [testmedia\n  broken: [")], 2),
        (["run", "--config", "does-not-exist.yml"], 2),
        (["run", "--config", write_config("badint.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nlayout:\n  min-cell: abc\n")], 2),
        (["run", "--config", write_config("badext.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nscan:\n  file-extensions: notamapping\n")], 2),
        (["run", "--config", write_config("oldrenderers.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nrenderers:\n  media: mpv\n")], 2),
        (["run", "--config", write_config("scalarpaths.yml",
            "media-paths: tests/testmedia\n")], 2),
        (["run", "--config", write_config("cache_dir_not_a_string.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nscan:\n  cache-dir: [cache]\n")], 2),
        (["run", "--config", write_config("twicerenderer.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nrenderers:\n  - type: mpv-video\n"
            "  - type: mpv-video\n    file-extensions: [gif]\n")], 2),
        (["run", "--config", write_config("norenderers.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nrenderers: []\n")], 2),
        (["run", "--config", write_config("noextend.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nrenderers:\n  - type: mpv-video\n"
            "    file-extensions: []\n")], 2),
        (["run", "--config", write_config("badduration.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nrenderers:\n  - type: mpv-slideshow\n"
            "    slide-duration: 0\n")], 2),
        (["run", "--config", write_config("infduration.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nrenderers:\n  - type: mpv-slideshow\n"
            "    slide-duration: .inf\n")], 2),
        (["run", "--config", write_config("nanduration.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nrenderers:\n  - type: mpv-slideshow\n"
            "    slide-duration: .nan\n")], 2),
        (["run", "--config", write_config("badlayout.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nlayout:\n  type: nonexistent\n")], 4),
        (["run", "--config", write_config("badrenderer.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nrenderers:\n  - type: nope\n")], 4),
        (["run", "--config", write_config("badfloat.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nlayout:\n  min-cell: 2.9\n")], 2),
        (["run", "--config", write_config("badinf.yml",
            f"media-paths:\n  - {rel(MEDIA)}\nscan:\n  workers: .inf\n")], 2),
        (["bogus-mode", "--config", "ok.yml"], 1),
        (["run", "--config", "ok.yml", "--tile-min", "x"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--tile-min", "61"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--tile-min", "0"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--tile-max", "61"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--tile-min", "9", "--tile-max", "6"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--only", "nope"], 1),
        (["scan", "--config", "ok.yml", "--only", "nope"], 1),
        (["run", "--config", "ok.yml", "--dry-run", "--only", "mpv-slideshow"], 1),
        (["--help"], 0),
        (["scan", "--config", write_config("unknownkey.yml", BASE + "weird-key: 1\n")], 0),
    ]

    def test_matrix(self):
        ok = write_config("ok.yml", BASE)
        for args, want in self.CASES:
            args = [a if a != "ok.yml" else ok for a in args]
            got, out = run_cli(args)
            if got != want:
                self.fail(f"{args[1:4]}: exit {got}, want {want} :: {out.splitlines()[:1]}")

    def test_config_reversed_tile_range_exits_2(self):
        """§6: tile-min > tile-max written in the config file is exit 2; a
        CLI-introduced conflict is exit 1 (test_matrix: --tile-min 9 --tile-max 6)."""
        conf = write_config("reversed.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "layout:\n  tile-min: 20\n  tile-max: 6\n")
        code, out = run_cli(["run", "--config", conf, "--dry-run"])
        self.assertEqual(code, 2)
        self.assertIn("tile-min", out)
        self.assertIn("tile-max", out)

    def test_unknown_renderer_option_is_a_warning_not_an_error(self):
        code, out = run_cli(["scan", "--config", write_config("unknownopt.yml",
            "media-paths:\n  - " + rel(MEDIA) + "\nrenderers:\n  - type: mpv-video\n"
            "    shaders: yes\nscan:\n  cache-dir: " + rel(CACHE) + "\n")])
        self.assertEqual(code, 0)
        self.assertIn("shaders", out)

    def test_no_media_survives_grouping_exits_3(self):
        conf = write_config("emptypool.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "    min-images: 100\n"      # more than the fixture pool holds
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 3\n  tile-max: 3\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png]\n")
        run_cli(["scan", "--config", conf])
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "1"])
        self.assertEqual(code, 3)
        self.assertIn("nothing to place", out)


class TestLayoutPluginOutput(unittest.TestCase):
    """§10.5: a layout plugin's output is held to the rect contract — a truthy
    non-sequence (a single Rect) is exit 3 naming the type, not a TypeError."""

    PLUGIN = os.path.join(ROOT, "src", "layouts", "single_rect.py")

    def setUp(self):
        # load_plugin imports src.layouts.<name> by file, so the fake plugin has
        # to live in the package for the tyler.py subprocess to see it.
        with open(self.PLUGIN, "w", encoding="utf-8", newline="\n") as f:
            f.write("from src.media import Rect\n"
                    "\n"
                    "class Layout:\n"
                    "    def plan(self, W, H, items, cfg):\n"
                    "        return Rect(0, 0, W, H)\n")
        self.addCleanup(os.remove, self.PLUGIN)
        self.conf = write_config("singlerect.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [png, mp4]\n"
            "layout:\n  type: single_rect\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, mp4]\n")

    def test_single_rect_return_is_exit_3_naming_the_type(self):
        code, out = run_cli(["run", "--config", self.conf, "--dry-run", "--seed", "1"])
        self.assertEqual(code, 3, out)
        self.assertIn("Rect", out)
        self.assertIn("not a list or tuple", out)


class TestBinariesFromPath(unittest.TestCase):
    """mpv and ffprobe are not config keys; each mode needs its own binary (§2, §5)."""

    @unittest.skipUnless(shutil.which("mpv") and shutil.which("ffprobe"),
                        "mpv and ffprobe must be on PATH")
    def test_scan_needs_ffprobe_run_needs_mpv(self):
        ok = write_config("ok.yml", BASE)
        mpv_only = os.path.join(TCT, "mpv_only")
        ffprobe_only = os.path.join(TCT, "ffprobe_only")
        os.makedirs(EMPTY_BIN, exist_ok=True)
        os.makedirs(mpv_only, exist_ok=True)
        os.makedirs(ffprobe_only, exist_ok=True)

        # Keep each PATH case independent even when the real mpv and ffprobe live in
        # the same directory. Dry run only checks PATH; scan only runs ffprobe, so a
        # stub is enough to prove the missing-binary exit code.
        with open(os.path.join(mpv_only, "mpv.bat"), "w", encoding="utf-8") as f:
            f.write("@echo off\nexit 0\n")
        with open(os.path.join(ffprobe_only, "ffprobe.bat"), "w", encoding="utf-8") as f:
            f.write("@echo off\nexit 0\n")

        cases = [
            (["scan", "--config", ok], 4, dict(os.environ, PATH=EMPTY_BIN)),
            (["run", "--config", ok, "--dry-run"], 4, dict(os.environ, PATH=EMPTY_BIN)),
            (["scan", "--config", ok], 4, dict(os.environ, PATH=mpv_only)),
            (["run", "--config", ok, "--dry-run", "--tile-min", "6", "--tile-max", "6"],
             0, dict(os.environ, PATH=mpv_only)),
            (["scan", "--config", ok], 0, dict(os.environ, PATH=ffprobe_only)),
            (["run", "--config", ok, "--dry-run", "--tile-min", "6", "--tile-max", "6"],
             4, dict(os.environ, PATH=ffprobe_only)),
        ]
        for args, want, env in cases:
            got, out = run_cli(args, env)
            self.assertEqual(got, want, f"{args}: exit {got}, want {want} :: {out}")

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe must be on PATH")
    def test_missing_binary_names_the_binary(self):
        code, out = run_cli(["scan", "--config", write_config("ok.yml", BASE)],
                            dict(os.environ, PATH=EMPTY_BIN))
        self.assertEqual(code, 4)
        self.assertIn("ffprobe", out)

    def test_com_shim_without_an_exe_is_fatal(self):
        """§6c: a `.com` launcher shim with no matching `.exe` on PATH is exit 4,
        not launched — the shim's child process would be orphaned by terminate()."""
        com_only = os.path.join(TCT, "com_only")
        os.makedirs(com_only, exist_ok=True)
        with open(os.path.join(com_only, "mpv.com"), "w", encoding="utf-8") as f:
            f.write("@echo off\nexit 0\n")
        ok = write_config("ok.yml", BASE)
        code, out = run_cli(["run", "--config", ok, "--dry-run"],
                            dict(os.environ, PATH=com_only))
        self.assertEqual(code, 4, out)
        # shutil.which spells the extension as PATHEXT has it (`.COM` here)
        self.assertIn("mpv.com", out.lower())
        self.assertIn("orphan", out)


class TestDefaultConfigGeneration(unittest.TestCase):
    """§6a: with no --config and no file, the scaffold is created and then validated."""

    def setUp(self):
        shutil.rmtree(os.path.join(FAKE_HOME, ".tyler"), ignore_errors=True)

    def test_scaffold_is_created_and_named_keys_are_reported(self):
        code, out = run_cli(["run"], HOME_ENV)
        self.assertEqual(code, 2)
        self.assertTrue(os.path.isfile(DEFAULT_YML), "the default config was not created")
        self.assertIn("media-paths", out)

    def test_scaffold_contents_match_renderer_defaults(self):
        run_cli(["run"], HOME_ENV)
        parsed = read_yaml(DEFAULT_YML)
        for entry in parsed["renderers"]:
            defaults = config.renderer_options(entry["type"], {})
            self.assertEqual(set(entry["file-extensions"]), set(defaults["file-extensions"]))
            for key, value in defaults.items():
                if key != "file-extensions":
                    self.assertEqual(entry.get(key), value)

    def test_scaffold_scan_extensions_are_the_renderer_union(self):
        run_cli(["run"], HOME_ENV)
        parsed = read_yaml(DEFAULT_YML)
        union = {e for r in parsed["renderers"] for e in r["file-extensions"]}
        self.assertEqual(set(parsed["scan"]["file-extensions"]), union)

    def test_scaffold_matches_the_spec_literal(self):
        run_cli(["run"], HOME_ENV)
        # §6b lives in the config subspec since the spec split; the index
        # tyler-spec.md only links to it.
        literal = re.search(r"### 6b\. Generated default config.*?```yaml\n(.*?)```",
                            read_text(os.path.join(ROOT, "docs/subspecs/config_file.md")), re.S)
        self.assertTrue(literal, "spec §6b has no config literal")
        want = yaml.safe_load(literal.group(1))
        got = read_yaml(DEFAULT_YML)
        # §6b: `workers` is the machine's own default, so the literal's number is an
        # example; every other key must match exactly.
        want["scan"]["workers"] = got["scan"]["workers"]
        self.assertEqual(want, got)

    def test_scaffold_records_the_machine_worker_default(self):
        run_cli(["run"], HOME_ENV)
        parsed = read_yaml(DEFAULT_YML)
        self.assertEqual(parsed["scan"]["workers"], config.default_workers())
        self.assertGreaterEqual(parsed["scan"]["workers"], 1)
        self.assertLessEqual(parsed["scan"]["workers"], os.cpu_count() or 1)

    def test_existing_config_is_never_rewritten(self):
        run_cli(["run"], HOME_ENV)
        before = read_text(DEFAULT_YML)
        run_cli(["run"], HOME_ENV)
        self.assertEqual(read_text(DEFAULT_YML), before)

    def test_explicit_missing_config_is_not_created(self):
        path = os.path.join(FAKE_HOME, "nope.yml")
        code, _ = run_cli(["run", "--config", path], HOME_ENV)
        self.assertEqual(code, 2)
        self.assertFalse(os.path.isfile(path))

    def test_filled_default_config_runs_without_a_flag(self):
        run_cli(["run"], HOME_ENV)
        with open(DEFAULT_YML, "w", encoding="utf-8", newline="\n") as f:
            f.write(BASE)
        self.assertEqual(run_cli(["scan"], HOME_ENV)[0], 0)
        code, out = run_cli(["run", "--dry-run", "--seed", "5",
                            "--tile-min", "6", "--tile-max", "6"], HOME_ENV)
        self.assertEqual(code, 0)
        self.assertIn("layout", out)


class TestSharedExtensionClaims(unittest.TestCase):
    """§6a: two renderers claiming one extension warn only when they cannot tell
    the files apart (§13.3)."""

    def config(self, name, video_exts, slide_exts):
        return write_config(name,
            f"media-paths:\n  - {rel(MEDIA)}\n"
            "renderers:\n"
            f"  - type: mpv-video\n    file-extensions: [{video_exts}]\n"
            f"  - type: mpv-slideshow\n    file-extensions: [{slide_exts}]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
            f"scan:\n  cache-dir: {rel(CACHE)}\n  max-depth: 50\n  file-extensions: [png, gif, mp4]\n")

    def test_gif_claimed_by_both_is_a_split_not_a_conflict(self):
        code, out = run_cli(["run", "--config",
                             self.config("gifsplit.yml", "mp4, gif", "png, gif"),
                             "--dry-run", "--seed", "1"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("is claimed by", out)

    def test_png_claimed_by_both_still_warns(self):
        code, out = run_cli(["run", "--config",
                             self.config("pngsplit.yml", "mp4, png", "png, gif"),
                             "--dry-run", "--seed", "1"])
        self.assertEqual(code, 0, out)
        self.assertIn("extension png is claimed by renderers[0] and renderers[1]", out)
        # The animated GIFs the slideshow declines are not silently video-claimed here:
        # nothing else lists gif, so they are warned away.
        self.assertIn("no renderer will play", out)

    def test_only_a_declared_split_suppresses_the_warning(self):
        # §13.3: the split is a declaration, not a probe — only GIF, the extension
        # both mpv plugins declare they share, is excused.
        def entry(name):
            return config.RendererConfig(name, config.renderer_options(name, {}))

        def plugin(name):
            instance = config.load_plugin(config.RENDERERS, name, "Renderer", "renderer")
            instance.options = config.renderer_options(name, {})
            return instance

        plugins = {"mpv_video": plugin("mpv-video"), "mpv_slideshow": plugin("mpv-slideshow")}
        video, slides = entry("mpv-video"), entry("mpv-slideshow")
        self.assertEqual(plugins["mpv_video"].shared_extensions(), {"gif"})
        self.assertTrue(config.declared_split(video, slides, plugins, "gif"))
        self.assertFalse(config.declared_split(video, slides, plugins, "png"))
        # A renderer that declares nothing is never assumed to split.
        undeclared = config.RendererConfig("other", {"file-extensions": {"gif"}})
        self.assertFalse(config.declared_split(video, undeclared, plugins, "gif"))

PATH_CACHE = os.path.join(TCT, "pathcache")
NO_MEDIA_CONFIG = (
    "media-paths: []\n"
    "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
    "  - type: mpv-slideshow\n    file-extensions: [png, gif]\n"
    "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
    f"scan:\n  cache-dir: {rel(PATH_CACHE)}\n  max-depth: 50\n"
    "  file-extensions: [png, gif, mp4]\n"
)


class TestPathArgument(unittest.TestCase):
    """§4a: the positional path arguments replace media-paths for one invocation."""

    def setUp(self):
        shutil.rmtree(FAKE_HOME, ignore_errors=True)
        shutil.rmtree(PATH_CACHE, ignore_errors=True)
        self.cfg = write_config("path.yml", NO_MEDIA_CONFIG)

    def cache_roots(self):
        roots = []
        for name in sorted(os.listdir(PATH_CACHE)):
            if not name.endswith(".cache"):
                continue    # the scan lock (§9a) and m3u playlists live here too
            roots.append(read_text(os.path.join(PATH_CACHE, name)).splitlines()[1])
        return roots

    def test_scan_with_a_path_ignores_the_config_media_paths(self):
        code, out = run_cli(["scan", "--config", self.cfg, MEDIA])
        self.assertEqual(code, 0, out)
        self.assertIn("candidates", out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}"])

    def test_relative_path_is_resolved_to_the_same_cache(self):
        # the CLI runs from the repo root, so a relative path is resolved against it
        code, out = run_cli(["scan", "--config", self.cfg, "tests/testmedia"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}"])

    def test_a_file_argument_scans_only_that_file(self):
        # A file entry names exactly that file, not the folder it sits in:
        # only it is probed, and only it lands in the cache.
        code, out = run_cli(["scan", "--config", self.cfg,
                            os.path.join(MEDIA, "1920x1080_a.png")])
        self.assertEqual(code, 0, out)
        self.assertIn("1 candidates", out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}"])
        self.assertEqual(list(read_cache(cache_file(PATH_CACHE, MEDIA))),
                         ["1920x1080_a.png"])

    def test_two_file_arguments_scan_only_those_two_files(self):
        code, out = run_cli(["scan", "--config", self.cfg,
                            os.path.join(MEDIA, "1920x1080_a.png"),
                            os.path.join(MEDIA, "640x360_v.mp4")])
        self.assertEqual(code, 0, out)
        self.assertIn("2 candidates", out)
        self.assertEqual(sorted(read_cache(cache_file(PATH_CACHE, MEDIA))),
                         ["1920x1080_a.png", "640x360_v.mp4"])

    def test_scanning_one_file_preserves_the_rest_of_the_cache(self):
        # Probing one file must not drop the folder's other rows: the
        # cache is per top directory (§7), the selection is per file.
        code, out = run_cli(["scan", "--config", self.cfg, MEDIA])
        self.assertEqual(code, 0, out)
        code, out = run_cli(["scan", "--config", self.cfg,
                            os.path.join(MEDIA, "1920x1080_a.png")])
        self.assertEqual(code, 0, out)
        self.assertIn("1 candidates", out)
        self.assertGreater(len(read_cache(cache_file(PATH_CACHE, MEDIA))), 1)

    def test_run_with_one_file_tiles_only_that_file(self):
        # The whole point of SendTo (§16f): one media file handed to
        # `run` tiles only that file, repeated to fill the tile count.
        code, out = run_cli(["run", "--config", self.cfg, "--dry-run", "--seed", "42",
                            "--tile-min", "6", "--tile-max", "6",
                            os.path.join(MEDIA, "1920x1080_a.png")])
        self.assertEqual(code, 0, out)
        self.assertIn("1 candidates", out)      # the implicit scan probed one file
        self.assertEqual(out.count("1920x1080_a.png"), 12)  # 6 tiles, path + command line

    def test_run_with_a_path_scans_it_before_tiling(self):
        code, out = run_cli(["run", "--config", self.cfg, "--dry-run", "--seed", "42",
                            "--tile-min", "6", "--tile-max", "6", MEDIA])
        self.assertEqual(code, 0, out)
        self.assertIn("candidates", out)      # the scan really ran
        self.assertIn("tile 1:", out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}"])

    def test_a_path_satisfies_the_required_media_paths_key(self):
        code, out = run_cli(["run", "--config", self.cfg, "--dry-run"])
        self.assertEqual(code, 2, out)
        self.assertIn("media-paths", out)

    def test_refresh_applies_to_the_implicit_scan(self):
        code, out = run_cli(["run", "--config", self.cfg, "--dry-run", "--seed", "3",
                            "--refresh", "--tile-min", "6", "--tile-max", "6", MEDIA])
        self.assertEqual(code, 0, out)
        self.assertNotIn("--refresh is a scan-mode flag", out)

    def test_a_path_with_no_config_uses_the_scaffold_and_still_runs(self):
        code, out = run_cli(["run", "--dry-run", "--seed", "1", "--tile-min", "6",
                            "--tile-max", "6", MEDIA], HOME_ENV)
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isfile(DEFAULT_YML), "the default config was not created")
        self.assertIn("tile 1:", out)

    def test_nonexistent_path_is_a_cli_error(self):
        missing = os.path.join(TCT, "no-such-media")
        for mode in ("scan", "run"):
            code, out = run_cli([mode, missing])
            self.assertEqual(code, 1, out)
            self.assertIn("does not exist", out)

    def test_several_paths_are_all_scanned(self):
        sub = os.path.join(MEDIA, "sub")
        code, out = run_cli(["scan", "--config", self.cfg, MEDIA, sub])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}", f"# root={sub}"])

    def test_paths_may_be_intermixed_with_flags(self):
        sub = os.path.join(MEDIA, "sub")
        code, out = run_cli(["scan", MEDIA, "--config", self.cfg, "--refresh", sub])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}", f"# root={sub}"])

    def test_duplicate_paths_are_scanned_once(self):
        code, out = run_cli(["scan", "--config", self.cfg, MEDIA, MEDIA])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}"])

    def test_run_with_several_paths_scans_them_all_before_tiling(self):
        sub = os.path.join(MEDIA, "sub")
        code, out = run_cli(["run", "--config", self.cfg, "--dry-run", "--seed", "42",
                            "--tile-min", "6", "--tile-max", "6", MEDIA, sub])
        self.assertEqual(code, 0, out)
        self.assertIn("candidates", out)      # the implicit scan really ran
        self.assertIn("tile 1:", out)
        self.assertEqual(self.cache_roots(), [f"# root={MEDIA}", f"# root={sub}"])

    def test_a_nonexistent_path_among_several_is_a_cli_error(self):
        missing = os.path.join(TCT, "no-such-media")
        for mode in ("scan", "run"):
            code, out = run_cli([mode, MEDIA, missing])
            self.assertEqual(code, 1, out)
            self.assertIn("does not exist", out)


class TestOnlyFlag(unittest.TestCase):
    """§4: --only limits the renderers a run tiles with; scan ignores it."""

    def setUp(self):
        self.ok = write_config("ok.yml", BASE)

    def test_unknown_renderer_is_a_cli_error(self):
        code, out = run_cli(["run", "--config", self.ok, "--dry-run", "--only", "nope"])
        self.assertEqual(code, 1)
        self.assertIn("not a renderer", out)

    def test_a_renderer_the_config_does_not_use_is_a_cli_error(self):
        # ok.yml configures mpv-video only, so mpv-slideshow matches nothing.
        code, out = run_cli(["run", "--config", self.ok, "--dry-run",
                            "--only", "mpv-slideshow"])
        self.assertEqual(code, 1)
        self.assertIn("matches none", out)

    def test_scan_ignores_only_with_a_warning(self):
        code, out = run_cli(["scan", "--config", self.ok, "--only", "mpv-video"])
        self.assertEqual(code, 0, out)
        self.assertIn("--only is a run-mode flag", out)


class TestRelativeConfigPaths(unittest.TestCase):
    """§6: a relative `media-paths` or `scan.cache-dir` entry is resolved against
    the working directory tyler is launched from."""

    def setUp(self):
        self.cache = os.path.join(TCT, "relative_cache")
        shutil.rmtree(self.cache, ignore_errors=True)

    def test_relative_entries_resolve_against_the_working_directory(self):
        # cwd is tests/: `testmedia` and `tct/relative_cache` resolve under it.
        # A tyler-root reading would look for <repo>/testmedia, which does not exist.
        cfg = write_config("relative.yml",
            "media-paths:\n  - testmedia\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [png, gif, mp4]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 15\n"
            "scan:\n  cache-dir: tct/relative_cache\n  max-depth: 50\n"
            "  file-extensions: [png, gif, mp4]\n")
        code, out = run_cli(["scan", "--config", cfg], cwd=TESTS)
        self.assertEqual(code, 0, out)
        self.assertIn("candidates", out)
        self.assertTrue(os.path.isfile(cache_file(self.cache, MEDIA)),
                        "the relative entry did not resolve against the working directory")


class TestDeterminismAndGeometry(unittest.TestCase):
    def setUp(self):
        self.ok = write_config("ok.yml", BASE)

    def _dry(self, seed, tile_min=6, tile_max=6):
        code, out = run_cli(["run", "--config", self.ok, "--dry-run", "--seed", str(seed),
                            "--tile-min", str(tile_min), "--tile-max", str(tile_max)])
        self.assertEqual(code, 0, f"dry-run seed {seed} failed: {out}")
        # The IPC pipe name carries the tyler pid and the tile's freshly drawn
        # registry id (§12b), so that token is the only one that legitimately
        # differs between two invocations of the same command.
        return re.sub(r"--input-ipc-server=tyler-\d+-[a-z0-9]+",
                      "--input-ipc-server=tyler-<pid>-<id>", out)

    def test_same_seed_gives_the_same_layout(self):
        self.assertEqual(self._dry(7), self._dry(7))

    def test_different_seed_gives_a_different_layout(self):
        self.assertNotEqual(self._dry(7), self._dry(99))

    def test_tiles_never_overlap_or_repeat_a_file(self):
        for seed in range(12):
            out = self._dry(seed, 4, 12)
            rects, paths = [], []
            for line in out.splitlines():
                if not line.startswith("tile "):
                    continue
                geo = line.split(":")[1].strip().split()[0]
                wh, x, y = geo.split("+")
                w, h = map(int, wh.split("x"))
                rects.append((int(x), int(y), w, h))
                paths.append(line.split()[-1])
            self.assertEqual(len(paths), len(set(paths)), f"seed {seed}: duplicate media")
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    x1, y1, w1, h1 = rects[i]
                    x2, y2, w2, h2 = rects[j]
                    self.assertFalse(x1 < x2 + w2 and x2 < x1 + w1 and y1 < y2 + h2 and y2 < y1 + h1,
                                     f"seed {seed}: overlapping tiles")

    def test_nested_media_paths_are_walked(self):
        nested = write_config("nested.yml",
            f"media-paths:\n  - {rel(MEDIA)}\n  - {rel(os.path.join(MEDIA, 'sub'))}\n"
            "renderers:\n  - type: mpv-video\n"
            f"scan:\n  cache-dir: {rel(os.path.join(TCT, 'nestedcache'))}\n")
        code, out = run_cli(["scan", "--config", nested])
        self.assertEqual(code, 0)
        self.assertIn("candidates", out)
        code, out = run_cli(["run", "--config", nested, "--dry-run", "--seed", "3",
                            "--tile-min", "6", "--tile-max", "6"])
        self.assertEqual(code, 0)
        self.assertTrue(any(line.startswith("tile ") for line in out.splitlines()))


class TestLegacyStdoutEncoding(unittest.TestCase):
    """The CLI writes UTF-8 whatever the locale's code page is (spec §9).

    A redirected stdout defaults to that legacy code page on Windows, so one
    filename outside the page used to kill the program mid-print - with
    `scan --verbose` after some probes ran but before the cache write, losing
    the directory's results. The child runs with PYTHONIOENCODING forced to
    cp1252 to reproduce that redirection without a console; a name with a
    character cp1252 cannot encode proves the output path.
    """

    NAME = "clip_Ō.mp4"

    def setUp(self):
        self.media = os.path.join(TCT, "enc_media")
        self.cache = os.path.join(TCT, "enc_cache")
        shutil.rmtree(self.media, ignore_errors=True)
        shutil.rmtree(self.cache, ignore_errors=True)
        os.makedirs(self.media)
        shutil.copy(os.path.join(MEDIA, "1000x1000_v.mp4"),
                    os.path.join(self.media, self.NAME))
        self.conf = write_config("enc.yml",
            f"media-paths:\n  - {rel(self.media)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 2\n  tile-max: 2\n"
            f"scan:\n  cache-dir: {rel(self.cache)}\n  max-depth: 50\n  file-extensions: [mp4]\n")
        self.legacy = dict(os.environ, PYTHONIOENCODING="cp1252")

    def test_scan_verbose_survives_a_code_page_the_name_fails(self):
        code, out = run_cli(["scan", "--verbose", "--config", self.conf], self.legacy)
        self.assertEqual(code, 0, out)
        self.assertIn(self.NAME, out)          # the NEW line printed, not crashed
        # The probes survived: the cache row is on disk, not lost with the print.
        self.assertIn(self.NAME,
                      read_text(cache_file(self.cache, self.media)))

    def test_dry_run_survives_a_code_page_the_name_fails(self):
        code, out = run_cli(["scan", "--config", self.conf], self.legacy)
        self.assertEqual(code, 0, out)
        code, out = run_cli(["run", "--config", self.conf, "--dry-run", "--seed", "5"],
                            self.legacy)
        self.assertEqual(code, 0, out)
        self.assertIn(self.NAME, out)          # the tile line printed, not crashed


if __name__ == "__main__":
    unittest.main()
