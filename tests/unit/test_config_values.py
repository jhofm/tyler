"""Integer config values are validated, never truncated (docs/tyler-spec.md §6c).

`int(2.9)` silently gives 2 and `int(float("inf"))` raises OverflowError, so the
loader must reject a float before converting it.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.config import ConfigError, DEFAULT_CACHE_DIR, _as_int, resolve_path

KEY = "scan.workers"
DEFAULT = 4


class TestAsInt(unittest.TestCase):
    def test_a_float_is_rejected_rather_than_truncated(self):
        for value in (2.9, 2.0, -0.5, 1e3):
            with self.assertRaises(ConfigError) as exc:
                _as_int(value, KEY, DEFAULT)
            self.assertIn("must be an integer", str(exc.exception))
            self.assertIn(repr(value), str(exc.exception))

    def test_yaml_infinity_is_an_error_and_not_an_overflow(self):
        with self.assertRaises(ConfigError) as exc:
            _as_int(float("inf"), KEY, DEFAULT)
        self.assertNotIn("OverflowError", str(exc.exception))

    def test_booleans_are_not_integers(self):
        for value in (True, False):
            with self.assertRaises(ConfigError):
                _as_int(value, KEY, DEFAULT)

    def test_a_quoted_integer_is_accepted(self):
        self.assertEqual(_as_int("42", KEY, DEFAULT), 42)
        self.assertEqual(_as_int(" 7 ", KEY, DEFAULT), 7)

    def test_a_quoted_float_is_still_an_error(self):
        with self.assertRaises(ConfigError):
            _as_int("2.9", KEY, DEFAULT)

    def test_a_garbage_value_is_an_error(self):
        for value in ("many", [], {"a": 1}, None.__class__):
            with self.assertRaises(ConfigError):
                _as_int(value, KEY, DEFAULT)

    def test_plain_integers_pass_through(self):
        self.assertEqual(_as_int(8, KEY, DEFAULT), 8)
        self.assertEqual(_as_int(0, KEY, DEFAULT), 0)     # range checks are elsewhere

    def test_absent_keys_use_the_default(self):
        self.assertEqual(_as_int(None, KEY, DEFAULT), DEFAULT)


def load_config_text(body: str):
    """Write `body` to a scratch config and load it, so exit-2 rules meet the real
    loader (§5)."""
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "config.yml")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(body)
    from src.config import load_config
    return load_config(path)


class TestFloatConfigValuesExit2(unittest.TestCase):
    """The same rule through `load_config`, so the CLI reports exit 2 (§5)."""

    def test_max_depth_and_min_cell_reject_floats(self):
        for body in (
            "media-paths: [tests/testmedia]\nscan:\n  max-depth: 3.7\n",
            "media-paths: [tests/testmedia]\nlayout:\n  min-cell: 2.9\n",
            "media-paths: [tests/testmedia]\nscan:\n  workers: .inf\n",
        ):
            with self.assertRaises(ConfigError) as exc:
                load_config_text(body)
            self.assertIn("must be an integer", str(exc.exception))

    def test_a_quoted_integer_still_loads(self):
        from unittest.mock import patch

        with patch("src.config.os.cpu_count", return_value=8):
            cfg = load_config_text("media-paths: [tests/testmedia]\nscan:\n  workers: \"3\"\n")
        self.assertEqual(cfg.scan.workers, 3)


class TestPathValuesExit2(unittest.TestCase):
    """A path key must be a path string, not a scalar or a mapping (§6)."""

    def test_media_paths_must_be_a_list_of_paths(self):
        for body, reason in (
            ("media-paths: tests/testmedia\n", "must be a list of paths"),
            ("media-paths: 5\n", "must be a list"),
            ("media-paths: {a: 1}\n", "must be a list"),
            ("media-paths: [5]\n", "is not a path string"),
            ("media-paths: [\"  \"]\n", "is not a path string"),
        ):
            with self.assertRaises(ConfigError) as exc:
                load_config_text(body)
            self.assertIn(reason, str(exc.exception))

    def test_a_list_of_paths_loads(self):
        cfg = load_config_text("media-paths:\n  - tests/testmedia\n")
        self.assertEqual(len(cfg.media_paths), 1)

    def test_cache_dir_must_be_a_path_string(self):
        for value in ("[cache]", "5", "{a: 1}", "true"):
            with self.assertRaises(ConfigError) as exc:
                load_config_text("media-paths: [tests/testmedia]\nscan:\n"
                                 f"  cache-dir: {value}\n")
            self.assertIn("scan.cache-dir must be a path string", str(exc.exception))

    def test_a_blank_or_absent_cache_dir_uses_the_default(self):
        for body in ("media-paths: [tests/testmedia]\n",
                     "media-paths: [tests/testmedia]\nscan:\n  cache-dir: \"\"\n"):
            self.assertEqual(load_config_text(body).scan.cache_dir,
                             resolve_path(DEFAULT_CACHE_DIR))

    def test_an_explicit_cache_dir_is_resolved_to_the_repo_root(self):
        cfg = load_config_text("media-paths: [tests/testmedia]\nscan:\n"
                               "  cache-dir: tests/tct/cache\n")
        self.assertTrue(cfg.scan.cache_dir.endswith(os.path.join("tests", "tct", "cache")))
        self.assertTrue(os.path.isabs(cfg.scan.cache_dir))


class TestRendererTypesCompareByModule(unittest.TestCase):
    """`mpv-video` and `mpv_video` import one plugin, so one entry covers both (§6)."""

    def test_both_spellings_of_a_plugin_count_as_one_entry(self):
        for first, second in (("mpv-video", "mpv_video"), ("mpv_video", "mpv-video")):
            body = ("media-paths: [tests/testmedia]\nrenderers:\n"
                    f"  - type: {first}\n    file-extensions: [mp4]\n"
                    f"  - type: {second}\n    file-extensions: [gif]\n")
            with self.assertRaises(ConfigError) as exc:
                load_config_text(body)
            self.assertIn("listed twice", str(exc.exception))

    def test_two_real_renderers_still_load(self):
        cfg = load_config_text("media-paths: [tests/testmedia]\nrenderers:\n"
                               "  - type: mpv-video\n"
                               "  - type: mpv_slideshow\n")
        self.assertEqual([r.type for r in cfg.renderers],
                         ["mpv-video", "mpv_slideshow"])


if __name__ == "__main__":
    unittest.main()
