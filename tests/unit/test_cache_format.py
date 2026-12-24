"""Unit tests for cache row parsing and cache-file naming (docs/tyler-spec.md §7, §8).

Pure functions: no files written, no processes started.
"""
import contextlib
import csv
import hashlib
import io
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.cache import (STEM_MAX, cache_file, cache_file_name, cache_root,
                       format_row, normalize, parse_row, read_cache, write_cache)
from src.mode_scan import _write_cache_atomic
from src.media import MediaItem, path_key


def parse(line):
    """Parse one cache line the way read_cache does."""
    return parse_row(next(csv.reader([line])))


class TestRowParsing(unittest.TestCase):
    def test_quoted_comma_round_trips(self):
        rel, w, h, ratio, weight, duration = parse('"weird, name (1).mp4",1280x720,16:9,,')
        self.assertEqual((rel, w, h, ratio), ("weird, name (1).mp4", 1280, 720, "16:9"))
        self.assertEqual(weight, 0.5)
        self.assertIsNone(duration)

    def test_doubled_quotes_unescape_to_one(self):
        self.assertEqual(parse('"say ""hi"".mp4",640x360,16:9,1.0,')[0], 'say "hi".mp4')

    def test_legacy_unquoted_rows_still_parse(self):
        rel, _, _, _, weight, duration = parse("a.mp4,1920x1080,16:9,0.9,120")
        self.assertEqual((rel, weight, duration), ("a.mp4", 0.9, 120))

    def test_malformed_rows_are_rejected(self):
        for line in ("garbage line without commas",
                     '"",800x600,4:3,,',
                     "a.mp4,not-dims,16:9,,",
                     "a.mp4,0x0,1:1,,"):
            self.assertIsNone(parse(line), f"{line} should be rejected")

    def test_weights_are_clamped_to_the_valid_range(self):
        for weight, want in (("2.5", 0.5), ("-1", 0.5), ("", 0.5), ("1.0", 1.0), ("0", 0.0)):
            self.assertEqual(parse(f"a.mp4,800x600,4:3,{weight},")[4], want)

    def test_relpath_is_returned_normalised(self):
        # `a.png` and `.\a.png` name the same file; parse_row must hand back the
        # normalised spelling so read_cache collapses them into one entry.
        self.assertEqual(parse(".\\a.png,800x600,4:3,,")[0], "a.png")
        self.assertEqual(parse(os.path.join("a", "b.png") + ",800x600,4:3,,")[0],
                         os.path.join("a", "b.png"))


class TestDuplicateSpellingsCollapse(unittest.TestCase):
    """A cache row whose relpath differs only in spelling is the same file."""

    def _write_cache_with_duplicate_spellings(self, path, root):
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n")
            f.write(f"# root={root}\n")
            writer = csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator="\n")
            writer.writerow(["a.png", "800x600", "4:3", "", ""])
            writer.writerow([os.curdir + os.sep + "a.png", "800x600", "4:3", "1.0", ""])

    def test_read_cache_yields_one_entry(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            self._write_cache_with_duplicate_spellings(path, "C:\\root")
            entries = read_cache(path)
            self.assertEqual(list(entries), ["a.png"])
            # First duplicate wins: the `.\a.png` row (weight 1.0) is dropped.
            self.assertEqual(entries["a.png"].weight, 0.5)

    def test_load_pool_yields_one_item(self):
        from src.config import Config, LayoutConfig, RendererConfig, ScanConfig
        from src.mode_run import load_pool

        class StubRenderer:
            def claims(self, item):
                return True

        with tempfile.TemporaryDirectory() as d:
            media = os.path.join(d, "media")
            os.makedirs(media)
            with open(os.path.join(media, "a.png"), "wb") as f:
                f.write(b"fake media")
            cache_dir = os.path.join(d, "cache")
            os.makedirs(cache_dir)
            path = cache_file(cache_dir, media)
            self._write_cache_with_duplicate_spellings(path, media)
            cfg = Config(
                media_paths=[media],
                renderers=[RendererConfig("mpv-slideshow", {"file-extensions": {"png"}})],
                layout=LayoutConfig("pack", 60, 6, 15),
                scan=ScanConfig(cache_dir, 50, {"png"}, 1),
            )
            pool = load_pool(cfg, [media], {"mpv-slideshow": StubRenderer()})
            self.assertEqual(len(pool), 1)
            self.assertEqual(pool[0].path, os.path.join(media, "a.png"))


class TestHeaderCommentsAreNotCsv(unittest.TestCase):
    """`# root=` is raw text: a comma in the media root must not poison parsing."""

    def test_comma_in_root_line_reads_back_with_no_warnings(self):
        entries = {
            "a.png": MediaItem("a.png", 800, 600, "4:3", 0.5, None),
            "b.png": MediaItem("b.png", 1280, 720, "16:9", 1.0, 30),
        }
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            write_cache(path, "D:\\media, stuff", ["a.png", "b.png"], entries)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = read_cache(path)
            self.assertEqual(err.getvalue(), "")
            self.assertEqual(got, entries)
            self.assertEqual(cache_root(path), "D:\\media, stuff")

    def test_genuinely_malformed_data_rows_still_warn(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write("# tyler-cache v1\n")
                f.write("# root=D:\\media, stuff\n")
                f.write('"a.png","800x600","4:3","",""\n')
                f.write("garbage line without commas\n")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = read_cache(path)
            # The comma-containing header must not warn; the broken data row must.
            self.assertEqual(err.getvalue().count("malformed cache line"), 1)
            self.assertIn("garbage line without commas", err.getvalue())
            self.assertEqual(list(got), ["a.png"])


class TestDamagedCacheDoesNotAbortScan(unittest.TestCase):
    """A cache the CSV parser itself cannot read (an oversized field, say) is
    one bad file: warn and read no entries from it — the scan keeps going with
    the remaining caches (§8 degradation, like the non-UTF-8 case)."""

    def _write_damaged_cache(self, path, root):
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n")
            f.write(f"# root={root}\n")
            f.write('"ok.png","800x600","4:3","",""\n')
            # Past the csv module's field-size limit the parser raises csv.Error,
            # which read_cache must not let escape (it would abort the scan).
            f.write('"big.png","' + "x" * (csv.field_size_limit() + 1) + '","4:3","",""\n')

    def test_oversized_field_warns_and_reads_no_entries(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            self._write_damaged_cache(path, "D:\\media")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = read_cache(path)
            self.assertEqual(got, {})
            self.assertIn("x.cache", err.getvalue())
            self.assertIn("field larger than field limit", err.getvalue())

    def test_a_damaged_cache_does_not_stop_the_other_caches(self):
        # scan() builds its cross-cache index by read_cache()ing every cache in
        # the directory; a damaged one must contribute no entries without
        # taking the rest down with it.
        with tempfile.TemporaryDirectory() as d:
            damaged = os.path.join(d, "damaged.cache")
            healthy = os.path.join(d, "healthy.cache")
            self._write_damaged_cache(damaged, "D:\\media")
            write_cache(healthy, "E:\\media", ["z.png"],
                        {"z.png": MediaItem("z.png", 640, 480, "4:3", 0.5, None)})
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cross = {}
                for path in (damaged, healthy):
                    root = cache_root(path)
                    self.assertTrue(root)          # headers are raw text, both readable
                    for rel, item in read_cache(path).items():
                        cross[os.path.join(root, rel).casefold()] = item
            self.assertIn("damaged.cache", err.getvalue())
            self.assertEqual(list(cross), [os.path.join("E:\\media", "z.png").casefold()])
            self.assertEqual(cross[os.path.join("E:\\media", "z.png").casefold()].width, 640)

class TestRowWriting(unittest.TestCase):
    def test_every_field_is_quoted_and_reads_back(self):
        item = MediaItem("weird, name.png", 1280, 720, "16:9", 0.8, 30)
        buffer = io.StringIO()
        csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\n").writerow(
            format_row("weird, name.png", item))
        line = buffer.getvalue()
        self.assertTrue(line.startswith('"weird, name.png"'))
        self.assertEqual(parse(line), ("weird, name.png", 1280, 720, "16:9", 0.8, 30))

    def test_default_weight_and_missing_duration_are_written_empty(self):
        item = MediaItem("a.png", 800, 600, "4:3", 0.5, None)
        self.assertEqual(format_row("a.png", item), ["a.png", "800x600", "4:3", "", ""])

    def test_an_animated_gif_loop_length_round_trips(self):
        # A GIF loop is shorter than a second most of the time, so the duration field
        # has to survive a fractional value (§8, §9c).
        for seconds, written in ((0.8, "0.8"), (1.0, "1"), (6.04, "6.04"), (6, "6")):
            row = format_row("a.gif", MediaItem("a.gif", 640, 480, "4:3", 0.5, seconds))
            self.assertEqual(row[4], written)
            self.assertEqual(parse(",".join(f'"{f}"' for f in row))[5], seconds)

    def test_write_cache_emits_rows_in_the_order_it_is_given(self):
        entries = {
            "z.png": MediaItem("z.png", 800, 600, "4:3", 0.5, None),
            "a.png": MediaItem("a.png", 1280, 720, "16:9", 0.5, None),
        }
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            write_cache(path, "C:\\root", ["a.png", "z.png"], entries)
            self.assertEqual(list(read_cache(path)), ["a.png", "z.png"])


class TestAtomicCacheWrites(unittest.TestCase):
    def test_each_writer_gets_a_separate_temp_directory(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            entries = {
                "a.png": MediaItem("a.png", 1280, 720, "16:9", 0.5, None),
                "b.png": MediaItem("b.png", 800, 600, "4:3", 0.5, None),
            }
            temp_dirs = []
            real_mkdtemp = tempfile.mkdtemp

            def fake_mkdtemp(*args, **kwargs):
                made = real_mkdtemp(*args, **kwargs)
                temp_dirs.append(made)
                return made

            with patch("src.mode_scan.tempfile.mkdtemp", fake_mkdtemp):
                _write_cache_atomic(path, "C:\\root", ["a.png", "b.png"], entries)
                _write_cache_atomic(path, "C:\\root", ["b.png", "a.png"], entries)

            self.assertEqual(len(temp_dirs), 2)
            self.assertEqual(len(set(temp_dirs)), 2)
            self.assertTrue(all(not os.path.isdir(p) for p in temp_dirs))
            self.assertEqual(list(read_cache(path)), ["b.png", "a.png"])

    def test_failed_atomic_write_leaves_no_temp_dir(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            temp_dirs = []
            real_mkdtemp = tempfile.mkdtemp

            def fake_mkdtemp(*args, **kwargs):
                made = real_mkdtemp(*args, **kwargs)
                temp_dirs.append(made)
                return made

            def fake_write_cache(*args, **kwargs):
                raise OSError("write failed")

            with patch("src.mode_scan.tempfile.mkdtemp", fake_mkdtemp), \
                 patch("src.mode_scan.write_cache", fake_write_cache):
                with self.assertRaises(OSError):
                    _write_cache_atomic(path, "C:\\root", ["a.png"], {})

            if temp_dirs:
                self.assertFalse(os.path.isdir(temp_dirs[0]))

    def test_a_held_destination_delays_publication_instead_of_aborting_it(self):
        """§8: a concurrent reader holding the destination open without
        delete sharing makes Windows abort os.replace (PermissionError,
        errno EACCES - measured); publication retries until the holder
        lets go instead of aborting the scan."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            first = {"a.png": MediaItem("a.png", 1280, 720, "16:9", 0.5, None)}
            second = {"b.png": MediaItem("b.png", 800, 600, "4:3", 0.5, None)}
            _write_cache_atomic(path, "C:\\root", ["a.png"], first)
            holder = open(path, "r")  # no delete sharing: blocks the replace

            def release():
                time.sleep(0.4)
                holder.close()

            releaser = threading.Thread(target=release)
            releaser.start()
            try:
                _write_cache_atomic(path, "C:\\root", ["b.png"], second)
            finally:
                releaser.join()
                holder.close()  # the releaser already closed it; idempotent
            self.assertEqual(list(read_cache(path)), ["b.png"])

    def test_a_permanently_held_destination_aborts_after_the_bound(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")
            holder = open(path, "x")  # create the destination and hold it
            try:
                with patch("src.mode_scan.PUBLISH_RETRY_SECONDS", 0.3):
                    started = time.monotonic()
                    with self.assertRaises(PermissionError):
                        _write_cache_atomic(path, "C:\\root", ["a.png"],
                                            {"a.png": MediaItem("a.png", 1, 1, "1:1", 0.5, None)})
                    self.assertLess(time.monotonic() - started, 2.0,
                                    "the retry ran past its bound")
            finally:
                holder.close()
            # The scratch directory is gone; only the held file remains.
            self.assertEqual(sorted(os.listdir(d)), ["x.cache"])

    def test_a_non_permission_error_propagates_at_once(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.cache")

            def refuse(src, dst):
                raise OSError("not a sharing violation")

            with patch("src.mode_scan.PUBLISH_RETRY_SECONDS", 2.0), \
                 patch("src.mode_scan.os.replace", side_effect=refuse):
                started = time.monotonic()
                with self.assertRaises(OSError):
                    _write_cache_atomic(path, "C:\\root", ["a.png"], {})
            self.assertLess(time.monotonic() - started, 1.0,
                            "a non-permission error was retried")


class TestCacheNaming(unittest.TestCase):
    """§7: one file per media root, named after the path plus a digest of it."""

    def test_name_carries_a_digest_of_the_resolved_path(self):
        self.assertRegex(cache_file_name(cache_file("cache", "D:\\Media\\clip")),
                         r"_[0-9a-f]{32}__media\.cache$")

    def test_paths_normalising_to_the_same_stem_get_different_files(self):
        self.assertNotEqual(cache_file("cache", "D:\\a_b"), cache_file("cache", "D:\\a.b"))

    def test_case_and_trailing_separators_are_the_same_root(self):
        self.assertEqual(cache_file("cache", "D:\\Media\\"), cache_file("cache", "d:\\media"))

    def test_casefold_merging_is_not_the_comparison_rule(self):
        # NTFS holds Straße and Strasse as distinct names; Unicode casefold()
        # merges them (ß -> ss), which would make both roots share one cache.
        self.assertNotEqual(cache_file("cache", "D:\\Straße"),
                            cache_file("cache", "D:\\Strasse"))
        self.assertNotEqual(cache_file("cache", "D:\\STRASSE"),
                            cache_file("cache", "D:\\Straße"))

    def test_a_deep_root_fits_one_ntfs_path_component(self):
        # This 223-character nested root normalizes to a 222-character stem: uncapped
        # the name would be 268 characters, past NTFS's 255 (§7).
        root = "D:\\media\\deep\\" + "\\".join(f"part{i:02d}" for i in range(1, 31))
        self.assertEqual(len(root), 223)
        name = cache_file_name(cache_file("cache", root))
        self.assertLessEqual(len(name), 255)
        # mode_scan.py writes through `<name>.tmp`, so that name has to fit as well.
        self.assertLessEqual(len(name) + len(".tmp"), 255)
        self.assertRegex(name, r"^[a-z0-9_]{1,%d}_[0-9a-f]{32}__media\.cache$" % STEM_MAX)

    def test_short_roots_are_not_truncated(self):
        self.assertEqual(normalize("D:\\Media\\clip"), "d_media_clip")

    def test_roots_capped_to_the_same_stem_keep_their_own_digest(self):
        prefix = "D:\\media\\" + "\\".join(f"part{i:03d}" for i in range(1, 40))
        a, b = cache_file("cache", prefix + "\\one"), cache_file("cache", prefix + "\\two")
        self.assertEqual(normalize(prefix + "\\one"), normalize(prefix + "\\two"))
        self.assertEqual(len(normalize(prefix + "\\one")), STEM_MAX)
        self.assertNotEqual(a, b)
        # The digest is of the whole path, not of the truncated stem.
        for top, path in ((prefix + "\\one", a), (prefix + "\\two", b)):
            digest = hashlib.md5(path_key(os.path.abspath(top)).encode("utf-8")).hexdigest()
            self.assertIn(digest, cache_file_name(path))


if __name__ == "__main__":
    unittest.main()
