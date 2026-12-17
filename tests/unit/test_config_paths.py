"""Path resolution for config entries (docs/tyler-spec.md §6).

A relative `media-paths` or `scan.cache-dir` entry is resolved against the
current working directory — wherever tyler was launched from — not against the
directory holding `tyler.py`.
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.config import resolve_path


class TestResolvePath(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.cwd = os.getcwd()   # what resolve_path sees; may differ in form from _tmp.name

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_a_relative_entry_is_anchored_to_the_cwd(self):
        os.mkdir("media")
        self.assertEqual(resolve_path("media"), os.path.join(self.cwd, "media"))

    def test_separators_are_normalised_to_the_native_form(self):
        self.assertEqual(resolve_path("media/sub"), resolve_path(os.path.join("media", "sub")))

    def test_a_relative_entry_with_dot_dot_stays_under_the_cwd(self):
        self.assertEqual(resolve_path("media/../other"), os.path.join(self.cwd, "other"))

    def test_an_absolute_entry_is_only_normalised(self):
        absolute = os.path.join(self.cwd, "media")
        self.assertEqual(resolve_path(absolute), absolute)
        self.assertEqual(resolve_path(absolute + os.sep), absolute)

    def test_home_expands_before_resolving(self):
        home = os.path.expanduser("~")
        self.assertEqual(resolve_path("~/.tyler/cache"),
                         os.path.join(home, ".tyler", "cache"))

    def test_the_same_entry_resolves_differently_from_different_cwds(self):
        # Resolution follows the working directory, not tyler's checkout: the
        # same entry means different things from different directories.
        self.assertEqual(resolve_path("media"), os.path.join(self.cwd, "media"))
        os.chdir(HERE)
        self.assertEqual(resolve_path("media"), os.path.join(HERE, "media"))


if __name__ == "__main__":
    unittest.main()