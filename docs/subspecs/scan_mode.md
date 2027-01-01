## 9. Scan mode

### 9a. Setup
Load config (exit 2 on failure). Resolve `ffprobe` from PATH (exit 4 if absent — scan is the only mode that probes). Resolve `media-paths` into the ordered list of top directories. `run`-only flags are accepted but warned about here (`--dry-run`, `--tile-min`, `--tile-max`); `run` likewise warns that `--refresh` is a scan flag.

**Cache-directory lock.** Each scan holds an exclusive OS lock on `<cache-dir>/scan.lock` (`src/cache.py::cache_dir_lock`, a `msvcrt.locking` byte-range lock) from before its first cache read through its last cache write, including the invalidation rewrites of §9d. Two scans over overlapping media directories would otherwise interleave read-modify-write: scan B reads a cache, scan A publishes a newer version of it, and B's atomic replace then lands B's older snapshot over A's — dropping A's probes and resurrecting rows A just invalidated. Serialising whole scans costs nothing on the common single-scan machine and makes every cache file's rewrite atomic across processes. The lock is taken exactly once per scan and is not re-entrant; a scan that waits longer than 5 s prints one `[scan] waiting for the scan.lock lock in <cache-dir> (another scan is running)` notice to stderr and keeps waiting. `Ctrl+C` interrupts the wait like any other point of a scan (§15 item 9). Only a conflicting lock is waited for: any other locking error surfaces at once with the lock path, so a filesystem that rejects byte-range locks cannot look like a scan that never ends; the descriptor is closed even if the explicit unlock fails. Readers need no lock: every publish is an atomic `os.replace` (§8), so a reader sees exactly one complete version of each cache file.

### 9b. Candidate collection
For each top directory, in config order, walk with an **explicit stack** (no recursion):

- top directory is depth 0; children are depth+1; stop descending at depth `scan.max-depth`. A top directory that came from *file* entries (a `media-paths` or positional file) is not walked at all: only the named files are candidates, in the order given, and the cache keeps every other row it already holds (§9f).
- Collect every file whose lower-cased extension is in `scan.file-extensions`. That list is the scan's own ceiling and is *not* limited by what a renderer accepts — a file scan caches but no renderer claims is skipped later, with a warning (§6, §13).
- Collection completes **before** probing, because the probe batch for a top directory (§9d) cannot start until its candidate list is complete.

### 9c. Existing cache
Read the cache for this top directory into a dict keyed by `relpath`. Missing file → empty dict.

### 9d. Per candidate
Unless `--refresh`:

1. Look for a line in **this** cache whose `relpath` equals the candidate's path relative to `root`.
2. Otherwise look in the index of every other `*.cache` file in `cache-dir` — built **once per
   scan run** and folded with each top directory's entries as they are written, so a nested top
   directory reuses what its parent just probed. Read its `# root=`, and match when
   `root_of_that_cache + line.relpath` equals the candidate's absolute path, compared
   with the OS's own case rule (`os.path.normcase`: case-insensitive on Windows, but
   `Straße` and `Strasse` stay distinct).
3. On a hit, copy the line into this cache with `relpath` recomputed relative to *this* root. **ffprobe is not run.**

On a miss, probe:

```
ffprobe -v error -print_format json -show_format -show_streams "<absolute path>"
```

- width/height = the **display** dimensions of the first stream in `streams` that has both `width` and `height` and is **not an attached picture** (`attached_pic` — embedded cover art, which precedes the real streams in some containers): the coded frame size times `sample_aspect_ratio` (anamorphic storage — 1280x720 coded with 2:1 pixels displays as 2560x720), swapped when the stream carries a ±90° rotation (side data `rotation`, in degrees, or the legacy `rotate` tag; 180° does not swap). A correction that cannot be computed is ignored, not fatal: a `sample_aspect_ratio` that does not parse as a number — or one that rounds to zero width — leaves the coded size, and a rotation that is not a finite number does not swap. mpv shows the corrected picture, so the cache and the layout must match it (§10.5). An attached picture decides the shape only when it is the only stream with dimensions.
- duration = `format.duration` if present, else that stream's `duration`; parsed to seconds, kept fractional (a GIF loop is usually under a second). If that stream reports `nb_frames` of 1, the duration is **empty** — a one-frame GIF carries a frame delay ffprobe reports as a duration, and reading it as a playtime would make mpv treat the file as a loop.
- If width/height cannot be determined → warning, skip, **no cache line**; if the candidate
  had an old row in this cache, in the cross-cache index, or in any other cache file whose
  `root` contains the path — overlapping roots each keep a copy under their own relpath —
  remove it from all of them. The failed paths of one top directory's batch are
  accumulated and removed in a single pass — each affected cache is read once and
  rewritten at most once, atomically (§8) — so the next
  ordinary scan cannot re-import it from a surviving copy and `--refresh` does not
  resurrect an unreadable file, and a refresh with many unreadable files does not
  re-read the same large caches once per failure. The read of each affected cache
  and its rewrite happen under the cache-directory lock (§9a), so a concurrent scan
  cannot publish a newer version of one of them in between.
- If ffprobe itself is absent at probe time (it was pre-checked, so this only happens if it is deleted mid-run) → exit 4.
- ffprobe's output is decoded explicitly as **UTF-8** — the encoding ffprobe always writes: JSON carrying a byte that is not valid UTF-8 (metadata copied from a foreign filename, say) is a probe failure — warning, skip, no cache line — not a crash of the scan.

**Parallel probing.** Every candidate steps 1–2 did not resolve is probed in one batch by a
thread pool of `scan.workers` threads (`subprocess.run` releases the GIL, so threads suffice;
the crawl in §9b stays serial — measured at ≈0.09 ms per entry, it is noise beside the ≈40 ms
ffprobe spawn). Results are keyed by absolute path and then consumed in collection order, so
the cache file, its warnings and the summary are identical for any worker count. A worker
count of 1 uses no pool at all. `Ctrl+C` mid-scan shuts the pool down with `cancel_futures`,
dropping queued probes; caches for top directories already finished are kept (§8).

### 9e. Progress
One line, rewritten with `\r`:

```
[scan] c_users_anon_downloads__media.cache 137/382 probed (36%)
```

Updated every 20 probes — serially (`--workers 1`) as well as through the thread pool; the
denominator is the number of files in this top directory that still
need probing, not the candidate count. `--verbose` prints one line per file instead (`NEW|CACHE|SKIP  <path>  1280x720`).

The CLI writes **UTF-8** whatever the console's code page is: a filename outside a legacy code page (cp1252, say) prints as-is instead of raising `UnicodeEncodeError` mid-print — and `scan --verbose` prints before the cache write, so a crash there would lose the directory's probes. Redirected stdout/stderr are reconfigured to UTF-8 at startup; Windows console streams already are UTF-8, so the reconfigure is a no-op there.

### 9f. Write & summary
After all candidates for a top directory are processed, write the cache file in full (existing entries + newly probed entries, in collection order of the candidate **relpaths**, not absolute paths). The write goes through a unique per-writer scratch directory under `scan.cache-dir`, then `os.replace()`s the file into place — retrying a briefly held destination for a bounded time, because a concurrent reader holding the file open without delete sharing makes Windows abort the replace (`PermissionError`, errno `EACCES`; measured as winerror 5) while any other error propagates at once; the scratch directory is removed after success or failure. Then print a per-cache summary:

```
c_users_anon_downloads__media.cache: 512 candidates, 498 entries, 27 reused, 14 skipped
```

Total across all top directories, then exit.

Exit 3 if **zero** candidates were found across all top directories.

---

[← Back to tyler-spec.md](../tyler-spec.md)
