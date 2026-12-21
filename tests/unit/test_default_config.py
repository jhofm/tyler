"""The default config is published atomically (docs/tyler-spec.md §6).

`ensure_default_config` used to `open(path, "x")`, making the scaffold visible at
the final path before a byte of it was written: a concurrent `run <path>` could see
the file exist, skip creation, and exit 2 reading empty/partial YAML. The scaffold
now goes to a temp file in the same directory and is published with `os.rename`,
which fails rather than overwriting on Windows, so the final path only ever appears
complete. The exit code on failure is unchanged (ConfigError -> EXIT_CONFIG, §5).
"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

import yaml

from src.config import (EXIT_CONFIG, ConfigError, default_config_text,
                        ensure_default_config)


class TestEnsureDefaultConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        # Never touch the real ~/.tyler/config.yml: redirect the default path.
        self.path = os.path.join(self.dir, "config.yml")
        patcher = patch("src.config.default_config_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_happy_path_writes_a_complete_valid_config(self):
        path, created = ensure_default_config()
        self.assertEqual(path, self.path)
        self.assertTrue(created)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(text, default_config_text())
        data = yaml.safe_load(text)          # parses: never partial YAML
        self.assertIn("media-paths", data)   # the required key is there
        self.assertEqual(os.listdir(self.dir), ["config.yml"])  # no temp left behind

    def test_the_parent_directory_is_created_when_missing(self):
        nested = os.path.join(self.dir, "tyler", "config.yml")
        with patch("src.config.default_config_path", return_value=nested):
            path, created = ensure_default_config()
        self.assertEqual(path, nested)
        self.assertTrue(created)
        self.assertTrue(os.path.isfile(nested))

    def test_an_existing_file_is_never_touched(self):
        with open(self.path, "w", encoding="utf-8", newline="\n") as f:
            f.write("media-paths: [mine]\n")
        path, created = ensure_default_config()
        self.assertEqual(path, self.path)
        self.assertFalse(created)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "media-paths: [mine]\n")

    def test_a_failed_publish_leaves_no_partial_file_at_the_path(self):
        with patch("src.config.os.rename", side_effect=OSError("disk full")):
            with self.assertRaises(ConfigError) as exc:
                ensure_default_config()
        self.assertEqual(exc.exception.code, EXIT_CONFIG)   # exit code stays 2 (§5)
        self.assertFalse(os.path.exists(self.path))         # no partial scaffold
        self.assertEqual(os.listdir(self.dir), [])          # no temp file left behind

    def test_a_concurrent_creator_wins_the_publish_race(self):
        # On Windows os.rename fails rather than overwriting. Simulate the race:
        # a concurrent publisher lands its file before our rename, which then
        # raises FileExistsError.
        sentinel = "media-paths: [concurrent]\n"

        def rival_publish(src, dst):
            with open(dst, "w", encoding="utf-8", newline="\n") as f:
                f.write(sentinel)
            raise FileExistsError(dst)

        with patch("src.config.os.rename", side_effect=rival_publish):
            path, created = ensure_default_config()
        self.assertEqual(path, self.path)
        self.assertFalse(created)                          # their file wins
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), sentinel)           # not overwritten
        self.assertEqual(os.listdir(self.dir), ["config.yml"])  # temp cleaned up


if __name__ == "__main__":
    unittest.main()