"""Functional-suite helpers: fixture generation must fail when ffmpeg fails (§15)."""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
TESTS = os.path.dirname(HERE)                              # tests
ROOT = os.path.dirname(TESTS)                              # repo root
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

import functional.support as support


class TestFixtureGeneration(unittest.TestCase):
    def test_failed_fixture_generation_is_not_marked_ready(self):
        original = support._fixtures_ready
        support._fixtures_ready = False
        try:
            fake_run = types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"ffmpeg failed")
            with patch.object(support.subprocess, "run", lambda *args, **kwargs: fake_run):
                with self.assertRaises(RuntimeError) as ctx:
                    support.ensure_fixtures()
            self.assertIn("ffmpeg failed", str(ctx.exception))
            self.assertFalse(support._fixtures_ready)
        finally:
            support._fixtures_ready = original

    def test_successful_fixture_generation_is_marked_ready(self):
        original = support._fixtures_ready
        support._fixtures_ready = False
        try:
            fake_run = types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            with patch.object(support.subprocess, "run", lambda *args, **kwargs: fake_run):
                support.ensure_fixtures()
            self.assertTrue(support._fixtures_ready)
        finally:
            support._fixtures_ready = original


if __name__ == "__main__":
    unittest.main()