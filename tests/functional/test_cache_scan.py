"""Functional suite: scan behaviour and cache files (docs/tyler-spec.md §7, §8).

Launches tyler.py for the scan paths, then reads the resulting cache files.
"""
import csv
import io
import os
import re
import shutil
import subprocess
import threading
import time
import unittest

from .support import (MEDIA, PYTHON, ROOT, TCT, rel, ensure_fixtures, read_text,
                      run_cli, write_config)

from src.cache import (LOCK_WAIT_NOTICE_SECONDS, cache_dir_lock, cache_file,
                       cache_file_name, read_cache)
from src.config import load_config
from src.mode_scan import collect_candidates

FFMPEG = shutil.which("ffmpeg")


def scan_config(cache, paths, extensions="[png, gif, mp4]", name="scan.yml", workers=""):
    return write_config(name,
        "media-paths:\n" + "".join(f"  - {rel(p)}\n" for p in paths) +
        "renderers:\n  - type: mpv-video\n    file-extensions: [png, gif, mp4]\n"
        "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 6\n"
        f"scan:\n  cache-dir: {rel(cache)}\n  max-depth: 50\n{workers}"
        f"  file-extensions: {extensions}\n")


def edit_cache_weight(path, rel_name, weight):
    """Set one row's weight column in place, keeping the file's header lines.

    Stands in for the user hand-editing the cache: the weight is a user-owned
    column (§8) that a scan must never overwrite.
    """
    with open(path, encoding="utf-8") as f:
        text = f.read()
    headers = [line for line in text.splitlines() if line.startswith("#")]
    rows = list(csv.reader(io.StringIO("\n".join(
        line for line in text.splitlines()
        if line and not line.startswith("#")))))
    edited = 0
    for row in rows:
        if row and row[0] == rel_name:
            row[3] = str(weight)
            edited += 1
    if not edited:
        raise AssertionError(f"no {rel_name!r} row in {path}")
    buf = io.StringIO()
    csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\n").writerows(rows)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(headers) + "\n")
        f.write(buf.getvalue())


class TestScan(unittest.TestCase):
    def setUp(self):
        ensure_fixtures()
        self.cache = os.path.join(TCT, "scan_cache")
        shutil.rmtree(self.cache, ignore_errors=True)
        self.conf = scan_config(self.cache, [MEDIA])

    def test_a_second_scan_reuses_every_cached_entry(self):
        first, out1 = run_cli(["scan", "--config", self.conf])
        second, out2 = run_cli(["scan", "--config", self.conf])
        self.assertEqual(first, 0, out1)
        self.assertEqual(second, 0, out2)
        entries = int(re.search(r"(\d+) entries", out2).group(1))
        reused = int(re.search(r"(\d+) reused", out2).group(1))
        self.assertGreater(entries, 0)
        self.assertEqual(reused, entries, "a rescan should reuse what it already cached")

    def test_refresh_reprobes_every_file(self):
        run_cli(["scan", "--config", self.conf])
        code, out = run_cli(["scan", "--config", self.conf, "--refresh"])
        self.assertEqual(code, 0, out)
        self.assertEqual(int(re.search(r"(\d+) reused", out).group(1)), 0)

    def test_a_file_ffprobe_cannot_read_is_skipped_with_a_warning(self):
        code, out = run_cli(["scan", "--config", self.conf, "--verbose"])
        self.assertEqual(code, 0, out)
        self.assertIn("ffprobe could not determine dimensions", out)
        self.assertIn("broken.png", out)

    def test_a_media_path_that_is_a_file_uses_its_directory(self):
        conf = scan_config(os.path.join(TCT, "file_entry_cache"),
                           [os.path.join(MEDIA, "sub", "640x360_h.png")], name="fileentry.yml")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isfile(
            cache_file(os.path.join(TCT, "file_entry_cache"),
                            os.path.join(MEDIA, "sub"))))

    @unittest.skipUnless(FFMPEG, "ffmpeg is needed to create an anamorphic fixture")
    def test_an_anamorphic_clip_is_cached_and_tiled_at_its_display_ratio(self):
        """§9c: probe caches display dimensions. A 1280x720 clip stored with 2:1
        pixels displays as 2560x720 (32:9), and the layout must size the tile for
        that — not for the coded 16:9."""
        media = os.path.join(TCT, "anamorphic_media")
        cache = os.path.join(TCT, "anamorphic_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        clip = os.path.join(media, "anamorphic.mp4")
        subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=red:size=1280x720", "-vf", "setsar=2/1",
                        "-frames:v", "10", clip], check=True)
        # A square control file: its tile must keep 1:1 while the anamorphic one
        # tiles as 32:9, proving the ratio comes from the cache, not the clip.
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"),
                    os.path.join(media, "square.png"))

        conf = scan_config(cache, [media], name="anamorphic.yml")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        item = read_cache(cache_file(cache, media))["anamorphic.mp4"]
        self.assertEqual((item.width, item.height), (2560, 720))
        self.assertEqual(item.ratio, "32:9")

        # scan → layout: the tile's rect is sized for the cached display ratio.
        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "1",
                             "--tile-min", "2", "--tile-max", "2"])
        self.assertEqual(code, 0, out)
        self.assertIn("32:9", out)
        self.assertIn("1:1", out)

    def test_a_scan_waits_while_another_process_holds_the_cache_lock(self):
        # §9a: scans that share a cache directory are serialised across
        # processes. A scan started while another process holds the lock must
        # wait for it, not race the holder's cache writes. The lock is held
        # *before* the child starts, and its lock-wait notice is awaited
        # before the holder lets go: a slow startup would otherwise pass this
        # vacuously, and a child that took the lock first would invert it.
        os.makedirs(self.cache, exist_ok=True)
        with cache_dir_lock(self.cache):
            proc = subprocess.Popen(
                [PYTHON, os.path.join(ROOT, "tyler.py"), "scan", "--config", self.conf],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            lines = []

            def drain():
                for line in proc.stdout:
                    lines.append(line)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            deadline = time.monotonic() + LOCK_WAIT_NOTICE_SECONDS + 60
            notice = None
            while time.monotonic() < deadline:
                notice = next((ln for ln in lines if "waiting for the" in ln), None)
                if notice is not None or proc.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertIsNotNone(
                notice, f"the scan never reached the lock wait: {''.join(lines)!r}")
            self.assertIsNone(
                proc.poll(),
                "the scan exited while another process held the cache-dir lock")
        # The holder lets go: the scan takes the lock, probes, publishes.
        reader.join(timeout=180)
        proc.wait(timeout=180)
        # The drain thread is done with the pipe; close it so the wrapper does
        # not end up as an unclosed-file ResourceWarning at GC.
        proc.stdout.close()
        out = "".join(lines)
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(os.path.isfile(cache_file(self.cache, MEDIA)))

    def test_no_supported_files_exits_3(self):
        empty = os.path.join(TCT, "nomedia")
        os.makedirs(empty, exist_ok=True)
        code, out = run_cli(["scan", "--config",
                            scan_config(os.path.join(TCT, "empty_cache"), [empty], name="empty.yml")])
        self.assertEqual(code, 3)
        self.assertIn("no supported media files", out)


class TestCacheFiles(unittest.TestCase):
    def setUp(self):
        ensure_fixtures()
        # The scratch caches are generated, never fixtures: start each case clean
        # so a cache from another checkout path cannot be counted (§15).
        shutil.rmtree(os.path.join(TCT, "collide"), ignore_errors=True)
        shutil.rmtree(os.path.join(TCT, "collide_cache"), ignore_errors=True)
        for name in ("a_b", "a.b"):
            os.makedirs(os.path.join(TCT, "collide", name), exist_ok=True)
            shutil.copy(os.path.join(MEDIA, "800x600_v.mp4"),
                        os.path.join(TCT, "collide", name, "clip.mp4"))

    def test_roots_that_normalise_to_the_same_stem_get_separate_caches(self):
        root_a = os.path.join(TCT, "collide", "a_b")
        root_b = os.path.join(TCT, "collide", "a.b")
        cache_dir = os.path.join(TCT, "collide_cache")
        conf = scan_config(cache_dir, [root_a, root_b], name="collide.yml")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        # One cache per root: the md5 of the resolved path separates two roots whose
        # normalised stems are identical (§7), so the count is checked against the
        # files this run wrote, not against whatever the directory happens to hold.
        for root in (root_a, root_b):
            self.assertTrue(os.path.isfile(cache_file(cache_dir, root)),
                            f"no cache written for {root}")
        caches = [f for f in os.listdir(cache_dir) if f.endswith(".cache")]
        self.assertEqual(len(caches), 2, f"expected one cache per root, got {caches}")

    def test_a_non_utf8_cache_file_does_not_abort_the_scan(self):
        """§7: one unreadable cache is a warning, not a failed scan of other media."""
        media = os.path.join(TCT, "binary_media")
        cache_dir = os.path.join(TCT, "binary_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache_dir, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"),
                    os.path.join(media, "one.png"))

        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, "not-ours.cache"), "wb") as f:
            f.write(b"# root=C:\\x\xff\xfe\x00\n\"one.png\",1,1,1:1,1.0,\n")

        conf = scan_config(cache_dir, [media], name="binary_cache.yml")
        code, out = run_cli(["scan", "--config", conf, "--refresh"])
        self.assertEqual(code, 0, f"scan aborted on a foreign cache: {out}")
        self.assertIn("not UTF-8", out)
        self.assertIn("one.png", read_cache(cache_file(cache_dir, media)))

    def test_a_deleted_file_keeps_its_row_but_is_not_played(self):
        """§8/§13: rescanning keeps rows for vanished files, run() skips them.

        The row and its edited weight are kept so a restored file reuses them; the
        pool must not contain a path that is no longer on disk, otherwise a run
        spends its relaunch budget on a missing tile.
        """
        media = os.path.join(TCT, "gone_media")
        cache_dir = os.path.join(TCT, "gone_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache_dir, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        doomed = os.path.join(media, "gone.png")
        keep = os.path.join(media, "keep.png")
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"), doomed)
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"), keep)

        conf = write_config("gone.yml",
            "media-paths:\n  - " + rel(media) + "\n"
            "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 2\n  tile-max: 2\n"
            f"scan:\n  cache-dir: {rel(cache_dir)}\n  max-depth: 50\n  file-extensions: [png]\n")

        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        os.remove(doomed)
        code, out = run_cli(["scan", "--config", conf, "--refresh"])
        self.assertEqual(code, 0, out)
        self.assertIn("gone.png", list(read_cache(cache_file(cache_dir, media))),
                      "the row for a deleted file was dropped from the cache")

        code, out = run_cli(["run", "--config", conf, "--dry-run", "--seed", "3",
                            "--tile-min", "2", "--tile-max", "2"])
        self.assertEqual(code, 0, out)
        self.assertIn("no longer exist", out)
        played = [line for line in out.splitlines() if line.startswith("tile ")]
        self.assertNotIn("gone.png", "\n".join(played),
                        "a vanished file was tiled anyway")
        self.assertIn("keep.png", "\n".join(played))

    def test_refresh_removes_a_row_whose_probe_now_fails(self):
        media = os.path.join(TCT, "refresh_fail_media")
        cache = os.path.join(TCT, "refresh_fail_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)

        target = os.path.join(media, "probe.png")
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"), target)
        conf = scan_config(cache, [media], name="refresh_fail.yml")

        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        cache_path = cache_file(cache, media)
        self.assertIn("probe.png", read_cache(cache_path))

        with open(os.path.join(MEDIA, "broken.png"), "rb") as f:
            bad = f.read()
        with open(target, "wb") as f:
            f.write(bad)

        code, out = run_cli(["scan", "--config", conf, "--refresh"])
        self.assertEqual(code, 0, out)
        self.assertIn("ffprobe could not determine dimensions", out)
        self.assertNotIn("probe.png", read_cache(cache_path))

    def test_refresh_after_a_case_only_rename_keeps_the_weight_and_one_row(self):
        """§8: --refresh re-spells the same file without losing the edit.

        A case-only rename (Photo.png -> photo.png) presents the cached row
        under a new spelling: the refresh must keep the weight the user
        edited on the old spelling's row and leave a single row under the
        new spelling - not reset the weight and keep both rows.
        """
        media = os.path.join(TCT, "rename_media")
        cache = os.path.join(TCT, "rename_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"),
                    os.path.join(media, "Photo.png"))
        conf = scan_config(cache, [media], name="rename.yml")

        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        cache_path = cache_file(cache, media)
        edit_cache_weight(cache_path, "Photo.png", 0.9)

        # NTFS accepts a case-only rename of the same file: the data stays,
        # only the cached spelling changes.
        os.rename(os.path.join(media, "Photo.png"),
                  os.path.join(media, "photo.png"))

        code, out = run_cli(["scan", "--config", conf, "--refresh"])
        self.assertEqual(code, 0, out)
        entries = read_cache(cache_path)
        self.assertEqual(list(entries), ["photo.png"],
                         f"the refresh left stale rows behind: {sorted(entries)}")
        self.assertEqual(entries["photo.png"].weight, 0.9,
                         "the edited weight was reset by the re-spelling")

    def test_a_failed_refresh_probe_does_not_resurrect_from_an_overlapping_root(self):
        """§9d: a failed probe drops the row from every cache that holds it.

        Parent and child overlap as media paths, so both cache files hold a copy
        of the same file under different relpaths. A refresh that covers only
        the parent root must invalidate the child's copy too: the cross-cache
        index is rebuilt from disk every run, so a surviving copy would be
        re-imported by the next ordinary scan without probing.
        """
        media = os.path.join(TCT, "overlap_media")
        child = os.path.join(media, "sub")
        cache = os.path.join(TCT, "overlap_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(child, exist_ok=True)

        stale = os.path.join(child, "stale.png")
        shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"), stale)
        both = scan_config(cache, [media, child], name="overlap_both.yml")
        parent_only = scan_config(cache, [media], name="overlap_parent.yml")
        parent_cache = cache_file(cache, media)
        child_cache = cache_file(cache, child)

        code, out = run_cli(["scan", "--config", both])
        self.assertEqual(code, 0, out)
        self.assertIn(os.path.join("sub", "stale.png"), read_cache(parent_cache))
        self.assertIn("stale.png", read_cache(child_cache))

        # Break the file, then refresh through the parent root alone: the probe
        # fails there, and the child's copy must be invalidated as well.
        with open(os.path.join(MEDIA, "broken.png"), "rb") as f:
            bad = f.read()
        with open(stale, "wb") as f:
            f.write(bad)
        code, out = run_cli(["scan", "--config", parent_only, "--refresh"])
        self.assertEqual(code, 0, out)
        self.assertIn("ffprobe could not determine dimensions", out)
        self.assertNotIn("stale.png", read_cache(child_cache),
                         "the failed probe left a stale copy in the child's cache")

        # An ordinary scan over both roots must re-probe and skip, never
        # re-import the stale row from either cache file.
        code, out = run_cli(["scan", "--config", both])
        self.assertEqual(code, 0, out)
        self.assertIn("ffprobe could not determine dimensions", out,
                      "the ordinary scan reused a stale row instead of re-probing")
        self.assertNotIn(os.path.join("sub", "stale.png"), read_cache(parent_cache))
        self.assertNotIn("stale.png", read_cache(child_cache))

    def test_rescan_writes_rows_in_collection_order(self):
        media = os.path.join(TCT, "order_media")
        cache = os.path.join(TCT, "order_cache")
        shutil.rmtree(media, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(media, exist_ok=True)

        for name in ("b.png", "a.png", "c.png"):
            shutil.copy(os.path.join(MEDIA, "1000x1000_d.png"), os.path.join(media, name))

        conf = scan_config(cache, [media], name="order.yml")
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)
        code, out = run_cli(["scan", "--config", conf])
        self.assertEqual(code, 0, out)

        expected = [os.path.relpath(p, media) for p in collect_candidates(media, 50, {"png"})]
        rows = list(read_cache(cache_file(cache, media)))
        self.assertEqual(rows, expected)

    @unittest.skipUnless(FFMPEG, "ffmpeg is needed to create a comma-named fixture")
    def test_a_comma_in_a_filename_survives_write_and_read(self):
        media = os.path.join(TCT, "commamedia")
        os.makedirs(media, exist_ok=True)
        target = os.path.join(media, "weird, name (1).mp4")
        subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=red:size=1280x720", "-frames:v", "1", target])
        cache = os.path.join(TCT, "comma_cache")
        shutil.rmtree(cache, ignore_errors=True)
        code, out = run_cli(["scan", "--config", scan_config(cache, [media], name="comma.yml"),
                            "--verbose"])
        self.assertEqual(code, 0, out)

        path = cache_file(cache, media)
        entries = read_cache(path)
        self.assertIn("weird, name (1).mp4", entries)
        self.assertEqual(entries["weird, name (1).mp4"].width, 1280)
        self.assertIn('"weird, name (1).mp4"', read_text(path))

    def test_a_cache_from_the_unquoted_format_is_still_read(self):
        cache = os.path.join(TCT, "legacy_cache")
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(cache, exist_ok=True)
        path = cache_file(cache, MEDIA)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n")
            f.write(f"# root={MEDIA}\n")
            f.write("1000x1000_v.mp4,1000x1000,1:1,,\n")
        code, out = run_cli(["run", "--config", scan_config(cache, [MEDIA], name="legacy.yml"),
                            "--dry-run", "--seed", "2", "--tile-min", "6", "--tile-max", "6"])
        self.assertEqual(code, 0, out)
        self.assertIn("1000x1000_v.mp4", out)

    def test_a_cache_recording_another_root_is_not_reused(self):
        cache = os.path.join(TCT, "foreign_cache")
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(cache, exist_ok=True)
        path = cache_file(cache, MEDIA)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n# root=D:\\definitely-not-here\n")
            f.write('"1920x1080_a.png",1920x1080,16:9,,\n')
        code, out = run_cli(["scan", "--config", scan_config(cache, [MEDIA], name="foreign.yml"),
                            "--verbose"])
        self.assertEqual(code, 0, out)
        self.assertIn("was written for", out)
        self.assertIn("1920x1080_a.png", out)          # re-probed, not inherited

    def test_run_rejects_a_cache_recorded_for_another_root(self):
        cache = os.path.join(TCT, "run_foreign_cache")
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(cache, exist_ok=True)
        path = cache_file(cache, MEDIA)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n# root=D:\\definitely-not-here\n")
            f.write('"1920x1080_a.png",1920x1080,16:9,,\n')
        code, out = run_cli(["run", "--config",
                            scan_config(cache, [MEDIA], name="foreign_run.yml"),
                            "--dry-run", "--seed", "2", "--tile-min", "6", "--tile-max", "6"])
        self.assertEqual(code, 3, out)
        self.assertIn("was written for", out)
        self.assertNotIn("1920x1080_a.png", out)

    def test_run_rejects_a_cache_with_no_root_header(self):
        cache = os.path.join(TCT, "no_root_cache")
        shutil.rmtree(cache, ignore_errors=True)
        os.makedirs(cache, exist_ok=True)
        path = cache_file(cache, MEDIA)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("# tyler-cache v1\n")
            f.write('"1920x1080_a.png",1920x1080,16:9,,\n')
        code, out = run_cli(["run", "--config",
                            scan_config(cache, [MEDIA], name="no_root_run.yml"),
                            "--dry-run", "--seed", "2", "--tile-min", "6", "--tile-max", "6"])
        self.assertEqual(code, 3, out)
        self.assertIn("has no '# root=' header", out)


class TestScanWorkers(unittest.TestCase):
    """`scan.workers` and `--workers` (docs/tyler-spec.md §6c, §9d): the cache must not
    depend on the worker count, and an over-core request is capped with a warning."""

    def setUp(self):
        ensure_fixtures()

    def conf(self, tag, workers=""):
        return scan_config(os.path.join(TCT, f"wc_{tag}"), [MEDIA],
                           name=f"workers_{tag}.yml", workers=workers)

    def test_worker_count_does_not_change_the_cache(self):
        serial = os.path.join(TCT, "wc_serial")
        parallel = os.path.join(TCT, "wc_parallel")
        shutil.rmtree(serial, ignore_errors=True)
        shutil.rmtree(parallel, ignore_errors=True)
        code, out = run_cli(["scan", "--config", self.conf("serial"),
                            "--refresh", "--workers", "1"])
        self.assertEqual(code, 0, out)
        code, out = run_cli(["scan", "--config", self.conf("parallel"),
                            "--refresh", "--workers", "8"])
        self.assertEqual(code, 0, out)
        names = sorted(os.listdir(serial))
        self.assertTrue(names, "no cache file was written")
        self.assertEqual(names, sorted(os.listdir(parallel)))
        for name in names:
            self.assertEqual(read_text(os.path.join(serial, name)),
                             read_text(os.path.join(parallel, name)),
                             f"worker count changed the cache bytes for {name}")

    def test_the_config_worker_value_is_used_and_capped(self):
        cfg = load_config(self.conf("cfg", "  workers: 3\n"))
        self.assertEqual(cfg.scan.workers, min(3, os.cpu_count() or 1))
        code, out = run_cli(["scan", "--config", self.conf("over", "  workers: 512\n")])
        self.assertEqual(code, 0, out)
        self.assertIn("scan.workers 512 exceeds the", out)
        self.assertIn(f"capped to {os.cpu_count() or 1}", out)

    def test_cli_workers_replace_the_config_value(self):
        code, out = run_cli(["scan", "--config", self.conf("override", "  workers: 1\n"),
                            "--workers", "512"])
        self.assertEqual(code, 0, out)
        self.assertIn("--workers 512 exceeds the", out)
        self.assertNotIn("scan.workers 512", out)

    def test_workers_below_one_is_a_cli_error(self):
        conf = self.conf("badflag")
        for value in ("0", "-4"):
            code, out = run_cli(["scan", "--config", conf, "--workers", value])
            self.assertEqual(code, 1, out)
            self.assertIn("--workers must be 1 or greater", out)
        code, out = run_cli(["scan", "--config", conf, "--workers", "many"])
        self.assertEqual(code, 1, out)

    def test_invalid_config_workers_is_exit_2(self):
        for value in ("0", "many"):
            code, out = run_cli(["scan", "--config",
                                 self.conf("badcfg_" + value, f"  workers: {value}\n")])
            self.assertEqual(code, 2, out)
            self.assertIn("scan.workers", out)

    def test_rescanning_with_workers_reuses_every_cached_entry(self):
        cache = os.path.join(TCT, "wc_reuse")
        shutil.rmtree(cache, ignore_errors=True)
        conf = scan_config(cache, [MEDIA], name="reuse.yml", workers="  workers: 6\n")
        first, out1 = run_cli(["scan", "--config", conf, "--workers", "8"])
        second, out2 = run_cli(["scan", "--config", conf, "--workers", "8"])
        self.assertEqual(first, 0, out1)
        self.assertEqual(second, 0, out2)
        entries = int(re.search(r"(\d+) entries", out2).group(1))
        reused = int(re.search(r"(\d+) reused", out2).group(1))
        self.assertGreater(entries, 0)
        self.assertEqual(reused, entries,
                         "the run-level cache index must not lose reuse")

    def test_a_nested_top_directory_reuses_its_parent_cache(self):
        cache = os.path.join(TCT, "wc_nested")
        shutil.rmtree(cache, ignore_errors=True)
        conf = scan_config(cache, [MEDIA, os.path.join(MEDIA, "sub")], name="nested.yml",
                           workers="  workers: 4\n")
        code, out = run_cli(["scan", "--config", conf, "--verbose"])
        self.assertEqual(code, 0, out)
        sub_cache = cache_file(cache, os.path.join(MEDIA, "sub"))
        self.assertTrue(os.path.isfile(sub_cache))
        # Two files under `sub`, none of them probed: they came from the parent's cache.
        summary = next(line for line in out.splitlines()
                       if line.startswith(cache_file_name(sub_cache)) and "reused" in line)
        self.assertIn("2 reused, 0 skipped", summary)
        self.assertEqual(len(read_cache(sub_cache)), 2)


if __name__ == "__main__":
    unittest.main()
