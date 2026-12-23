"""One Windows-compatible path comparison everywhere (`media.path_key`).

Root deduplication (§4/§9b), cache naming (§7), cross-cache reuse and
invalidation (§9d) and pool building (§14) compare paths with `path_key` —
`os.path.normcase`, the file system's own case rule — not Unicode
`casefold()`, which merges distinct NTFS names such as `Straße`/`Strasse`.
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.cache import cache_file, write_cache
from src.config import Config, LayoutConfig, RendererConfig, ScanConfig
from src.media import MediaItem, path_key, top_dirs
from src.mode_run import load_pool


class TestPathKey(unittest.TestCase):
    def test_ascii_case_is_folded(self):
        self.assertEqual(path_key("C:\\Media\\Clip.mp4"), path_key("c:\\media\\clip.mp4"))

    def test_casefold_merging_stays_apart(self):
        # NTFS: two distinct names. casefold() would merge them (ß -> ss).
        self.assertNotEqual(path_key("C:\\media\\Straße"), path_key("C:\\media\\Strasse"))


class TestTopDirs(unittest.TestCase):
    def test_distinct_ntfs_names_are_both_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            strasse = os.path.join(tmp, "Straße")
            strassen = os.path.join(tmp, "Strasse")
            os.mkdir(strasse)
            os.mkdir(strassen)
            tops = top_dirs([strasse, strassen])
            self.assertEqual(sorted(tops), sorted([strasse, strassen]))

    def test_case_variants_of_one_directory_collapse(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "Media")
            os.mkdir(media)
            tops = top_dirs([media, media.upper()])
            self.assertEqual(tops, [media])


class TestPool(unittest.TestCase):
    def test_same_relpath_under_distinct_ntfs_roots_stays_in_the_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = os.path.join(tmp, "cache")
            os.mkdir(cache_dir)
            tops = []
            for name in ("Straße", "Strasse"):
                top = os.path.join(tmp, name)
                os.mkdir(top)
                with open(os.path.join(top, "a.mp4"), "wb"):
                    pass
                write_cache(cache_file(cache_dir, top), top, ["a.mp4"],
                            {"a.mp4": MediaItem("a.mp4", 1920, 1080, "16:9", 0.5, None)})
                tops.append(top)
            cfg = Config(
                media_paths=tops,
                renderers=[RendererConfig("mpv-video", {"file-extensions": {"mp4"}})],
                layout=LayoutConfig("pack", 60, 6, 15),
                scan=ScanConfig(cache_dir, 50, set(), 1),
            )
            pool = load_pool(cfg, tops, {})
            self.assertEqual(sorted(p.path for p in pool),
                             sorted(os.path.join(t, "a.mp4") for t in tops))

    def test_claims_receives_an_absolute_path_not_a_cache_relative_one(self):
        # A plugin that inspects the file itself must be handed the path the
        # tile will play: the cache row is relative to the media root, and a
        # relative path resolves against the shell's cwd - a different file
        # (or none) than the tile's (§13.3).
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = os.path.join(tmp, "cache")
            os.mkdir(cache_dir)
            top = os.path.join(tmp, "Media")
            os.mkdir(top)
            media = os.path.join(top, "a.gif")
            with open(media, "wb") as f:
                f.write(b"GIF89a")
            write_cache(cache_file(cache_dir, top), top, ["a.gif"],
                        {"a.gif": MediaItem("a.gif", 100, 100, "1:1", 0.5, None)})
            cfg = Config(
                media_paths=[top],
                renderers=[RendererConfig("gifchecker", {"file-extensions": {"gif"}})],
                layout=LayoutConfig("pack", 60, 6, 15),
                scan=ScanConfig(cache_dir, 50, set(), 1),
            )
            seen = []

            class FilePeeking:
                def claims(self, item):
                    seen.append(item.path)
                    return os.path.isfile(item.path)

            pool = load_pool(cfg, [top], {"gifchecker": FilePeeking()})
            self.assertEqual(seen, [media])
            self.assertEqual([p.path for p in pool], [media])
            self.assertEqual(pool[0].renderer, "gifchecker")


if __name__ == "__main__":
    unittest.main()