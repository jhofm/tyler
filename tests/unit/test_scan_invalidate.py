"""Unit tests for the cross-cache invalidation in src/mode_scan.py (§9d).

A failed probe must drop its row from every *other* cache whose root contains
the path, and one batch of failures must walk the cache directory once and
rewrite each affected cache at most once, however many probes failed.
"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.cache import cache_file, read_cache, write_cache
from src.media import MediaItem
from src.mode_scan import _invalidate_other_copies, _write_cache_atomic


def item(rel):
    return MediaItem(rel, 1280, 720, "16:9", 0.5, None)


class TestInvalidateOtherCopies(unittest.TestCase):
    """Three caches over overlapping and sibling roots; the child's file is
    held by the parent and child caches under different relpaths."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = tmp.name
        self.parent = os.path.join(base, "parent")
        self.child = os.path.join(self.parent, "child")
        self.sibling = os.path.join(base, "sibling")
        for d in (self.parent, self.child, self.sibling):
            os.makedirs(d)
        self.cache_dir = os.path.join(base, "caches")
        os.makedirs(self.cache_dir)
        self.parent_child_rel = os.path.join("child", "f.png")
        self.parent_cache = cache_file(self.cache_dir, self.parent)
        write_cache(self.parent_cache, self.parent, [self.parent_child_rel],
                    {self.parent_child_rel: item("f.png")})
        self.child_cache = cache_file(self.cache_dir, self.child)
        write_cache(self.child_cache, self.child, ["f.png"], {"f.png": item("f.png")})
        self.sibling_cache = cache_file(self.cache_dir, self.sibling)
        write_cache(self.sibling_cache, self.sibling, ["g.png"], {"g.png": item("g.png")})
        self.failed_file = os.path.join(self.child, "f.png")

    def run_invalidation(self, failed, current=None):
        """Run one invalidation pass with the atomic writer counted."""
        if current is None:
            current = self.child_cache
        real = _write_cache_atomic
        calls = []

        def counting(path, *args, **kwargs):
            calls.append(path)
            return real(path, *args, **kwargs)

        with patch("src.mode_scan._write_cache_atomic", side_effect=counting):
            _invalidate_other_copies(self.cache_dir, current, failed)
        return calls

    def test_a_failure_drops_the_row_from_the_overlapping_cache(self):
        calls = self.run_invalidation([self.failed_file])
        self.assertEqual(calls, [self.parent_cache])
        self.assertEqual(list(read_cache(self.parent_cache)), [])
        # The cache being written and the unrelated sibling are untouched.
        self.assertEqual(list(read_cache(self.child_cache)), ["f.png"])
        self.assertEqual(list(read_cache(self.sibling_cache)), ["g.png"])

    def test_many_failures_in_one_cache_rewrite_it_at_most_once(self):
        other = os.path.join(self.parent, "other")
        os.makedirs(other)
        other_rel = os.path.join("other", "h.png")
        write_cache(self.parent_cache, self.parent, [self.parent_child_rel, other_rel],
                    {self.parent_child_rel: item("f.png"), other_rel: item("h.png")})
        calls = self.run_invalidation([self.failed_file, os.path.join(other, "h.png")])
        self.assertEqual(calls, [self.parent_cache])
        self.assertEqual(list(read_cache(self.parent_cache)), [])

    def test_a_failure_no_other_cache_holds_rewrites_nothing(self):
        lone = os.path.join(self.sibling, "only-here.png")
        calls = self.run_invalidation([lone])
        self.assertEqual(calls, [])
        self.assertEqual(list(read_cache(self.parent_cache)), [self.parent_child_rel])
        self.assertEqual(list(read_cache(self.sibling_cache)), ["g.png"])

    def test_an_empty_failure_list_touches_nothing(self):
        calls = self.run_invalidation([])
        self.assertEqual(calls, [])
