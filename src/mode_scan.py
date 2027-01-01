"""Scan mode (docs/tyler-spec.md §9): walk each top directory, probe every candidate
(only the named files, when the top came from file entries),
file with ffprobe, and write one cache file per top directory.

`scan` is the only code that touches ffprobe; the run mode reads the caches this
module writes (§8), never probes. Scans that share a cache directory are
serialised across processes by `cache_dir_lock` (§9a).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from src.cache import (cache_dir_lock, cache_file, cache_file_name, cache_root,
                       read_cache, write_cache)
from src.config import (
    Config,
    EXIT_BINARY,
    EXIT_NOTHING,
    EXIT_OK,
    fail,
    require_on_path,
    warn,
)
from src.media import MediaItem, explicit_by_top, path_key, ratio_label, top_dirs


# A concurrent reader - a `run` loading the cache, an antivirus scan, an
# Explorer preview - can hold the destination open without delete sharing,
# and Windows then aborts os.replace with EACCES (measured: PermissionError,
# errno 13, winerror 5; ERROR_SHARING_VIOLATION maps to the same errno).
# Publication retries for a bounded time so a short-lived holder cannot
# abort a scan that is holding the scan-dir lock; every other error
# propagates at once.
PUBLISH_RETRY_SECONDS = 5.0
PUBLISH_RETRY_INTERVAL = 0.1


def _publish(temp_path: str, path: str) -> None:
    """os.replace `temp_path` onto `path`, retrying a briefly held destination."""
    deadline = time.monotonic() + PUBLISH_RETRY_SECONDS
    while True:
        try:
            os.replace(temp_path, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(PUBLISH_RETRY_INTERVAL)


def _write_cache_atomic(path: str, root: str, order, entries: dict) -> None:
    """Write a cache through a unique temp file and replace it atomically (§8).

    The scratch directory is per writer, so two scans of the same root cannot share
    `<path>.tmp`; it is removed after a successful replace or on any failure. The
    replace itself retries a destination a concurrent reader briefly holds open
    (`_publish`), so a short-lived reader delays publication instead of
    aborting the scan.
    """
    temp_dir = tempfile.mkdtemp(prefix="tyler-scan-", dir=os.path.dirname(path))
    temp_path = os.path.join(temp_dir, "cache")
    try:
        write_cache(temp_path, root, order, entries)
        _publish(temp_path, path)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _invalidate_other_copies(cache_dir: str, current: str, failed: list) -> None:
    """Drop the failed candidates' rows from every *other* cache in `cache_dir` (§9d).

    A failed probe removes the row from the cache being written and from the
    in-memory cross-cache index, but overlapping roots — a parent and a child
    listed as media paths — keep their own cache files, each holding a copy of
    the row under a different relpath. The index is rebuilt from disk every
    run, so a surviving copy would be re-imported by the next ordinary scan
    without probing. `failed` collects the absolute paths whose probes failed
    during one top directory's batch: the directory is walked once, every
    cache is read once, and each affected cache is rewritten atomically (§8)
    at most once, however many of its rows failed. The caller holds the
    cache-directory lock (§9a), so no concurrent scan can publish a newer
    version of one of these files between the read and the replace.
    """
    targets = {path_key(p) for p in failed}
    if not targets:
        return
    for name in os.listdir(cache_dir):
        if not name.endswith(".cache"):
            continue
        full = os.path.join(cache_dir, name)
        if path_key(full) == path_key(current):
            continue
        root = cache_root(full)
        if not root:
            continue
        prefix = path_key(root).rstrip("\\/") + os.sep
        if not any(target.startswith(prefix) for target in targets):
            continue
        entries = read_cache(full)
        stale = [rel for rel in entries
                 if path_key(os.path.join(root, rel)) in targets]
        if not stale:
            continue
        for rel in stale:
            del entries[rel]
        _write_cache_atomic(full, root, list(entries), entries)


def collect_candidates(top: str, max_depth: int, extensions: set) -> list:
    out = []
    stack = [(top, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as e:
            warn(f"cannot read directory {directory}: {e}")
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if depth < max_depth:
                    stack.append((entry.path, depth + 1))
            else:
                ext = os.path.splitext(entry.name)[1].lower().lstrip(".")
                if ext in extensions:
                    out.append(entry.path)
    return out


def _rotation_degrees(stream: dict) -> float:
    """The stream's display rotation in degrees.

    Side data first — ffprobe reports a Display Matrix's `rotation` in degrees —
    then the legacy `rotate` stream tag older files carry. Either missing or
    unparsable means no rotation.
    """
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and side.get("side_data_type") == "Display Matrix":
            try:
                return float(side.get("rotation"))
            except (TypeError, ValueError):
                pass
    try:
        return float((stream.get("tags") or {}).get("rotate"))
    except (TypeError, ValueError):
        return 0.0


def _display_dimensions(stream: dict):
    """Coded frame size → the size a player shows (docs/tyler-spec.md §9c).

    mpv applies both corrections automatically, so the cache must hold what is
    displayed or the layout sizes rects for the wrong ratio (§10.5):
      * `sample_aspect_ratio` — anamorphic storage, e.g. 1280x720 coded with 2:1
        pixels displays as 2560x720;
      * rotation — a ±90° display matrix (or legacy `rotate` tag) swaps width
        and height; 180° does not.
    """
    from math import isfinite

    width, height = int(stream["width"]), int(stream["height"])
    sar = stream.get("sample_aspect_ratio")
    if sar:
        num, _, den = str(sar).partition(":")
        try:
            display_width = round(width * (float(num) / (float(den) if den else 1.0)))
        except (ValueError, ZeroDivisionError, OverflowError):
            pass
        else:
            if display_width > 0:
                width = display_width
    rotation = _rotation_degrees(stream)
    if isfinite(rotation) and round(rotation % 360) % 360 in (90, 270):
        width, height = height, width
    return width, height


def _parse_probe(data: dict):
    """Parsed ffprobe JSON → (display width, display height, seconds), or None.

    Split out of `probe()` so the display-dimension corrections are testable
    with crafted JSON, without needing a file whose container carries them.
    """
    width = height = None
    stream_duration = None
    frames = None
    # An embedded cover art stream can precede the real streams in some
    # containers; it decides the tile's shape only when it is the only stream
    # with dimensions (§9c).
    picture = None
    for stream in data.get("streams", []):
        if "width" not in stream or "height" not in stream:
            continue
        if (stream.get("attached_pic")
                or (stream.get("disposition") or {}).get("attached_pic")
                or (stream.get("dispositions") or {}).get("attached_pic")):
            if picture is None:
                picture = stream
            continue
        width, height = _display_dimensions(stream)
        stream_duration = stream.get("duration")
        frames = stream.get("nb_frames")
        break
    if width is None and picture is not None:
        width, height = _display_dimensions(picture)
        stream_duration = picture.get("duration")
        frames = picture.get("nb_frames")
    if not width or not height:
        return None
    # One frame is a still: mpv shows it as an image and there is no loop to time.
    # A single-frame GIF reports a duration (its frame delay), so the frame count
    # is what decides, not the duration.
    if frames is not None:
        try:
            if int(frames) <= 1:
                return width, height, None
        except ValueError:
            pass
    duration = data.get("format", {}).get("duration") or stream_duration
    try:
        seconds = round(float(duration), 3) if duration is not None else None
    except (TypeError, ValueError):
        seconds = None
    return width, height, seconds


def probe(ffprobe: str, path: str):
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, timeout=30,
        )
    except FileNotFoundError:
        fail(EXIT_BINARY, "ffprobe vanished during scanning")
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    try:
        # ffprobe always writes UTF-8 JSON, so decode it as such explicitly
        # instead of leaning on json.loads's byte sniffing. Bytes that are not
        # valid UTF-8 stay a probe failure (spec §9): UnicodeDecodeError is a
        # ValueError, so the caller warns and skips.
        data = json.loads(proc.stdout.decode("utf-8"))
    except (json.JSONDecodeError, ValueError):
        return None
    return _parse_probe(data)


def _progress(count: int, total: int, name: str):
    """The §9e line, rewritten in place."""
    sys.stdout.write(f"\r[scan] {name} {count}/{total} probed "
                     f"({count * 100 // total}%)")
    sys.stdout.flush()


def probe_batch(pool, ffprobe: str, paths: list, name: str, verbose: bool) -> dict:
    """Probe every path, returning {absolute path: (w, h, seconds) or None}.

    Results are keyed by path so the caller consumes them in candidate order: the
    cache file and its warnings are identical to a serial scan whatever the worker
    count is (§9d). `pool is None` means serial, no threads - and a serial scan
    still reports progress every 20 probes (§9e), probing and counting in one
    lazy pass rather than through an executor.
    """
    if pool is None or len(paths) < 2:
        done = {}
        for count, p in enumerate(paths, 1):
            done[p] = probe(ffprobe, p)
            if not verbose and count % 20 == 0:
                _progress(count, len(paths), name)
        return done
    done = {}
    futures = {pool.submit(probe, ffprobe, p): p for p in paths}
    for count, future in enumerate(as_completed(futures), 1):
        done[futures[future]] = future.result()
        if not verbose and count % 20 == 0:
            _progress(count, len(paths), name)
    return done


def scan(cfg: Config, refresh: bool, verbose: bool) -> int:
    # §2: ffprobe is not a config key — it must be on PATH. Resolved here so any
    # entry point (CLI or in-process caller) has it.
    cfg.ffprobe_path = require_on_path("ffprobe", "scan")
    tops = top_dirs(cfg.media_paths)
    explicit = explicit_by_top(cfg.media_paths)
    if not tops:
        fail(EXIT_NOTHING, "no existing media-paths entry to scan")
    os.makedirs(cfg.scan.cache_dir, exist_ok=True)
    # §9a: one exclusive lock per cache directory for the whole run. Both cache
    # write paths — the ordinary publish in `_scan_tops` and the invalidation of
    # overlapping copies (§9d) — run under it, so a concurrent scan can never
    # read a cache and then replace it with a snapshot that discards rows the
    # other scan published in between. Readers need no lock: every cache file
    # is replaced atomically (§8), so a reader sees exactly one complete version.
    with cache_dir_lock(cfg.scan.cache_dir):
        totals = _scan_tops(cfg, refresh, verbose, tops, explicit)
    if totals["candidates"] == 0:
        fail(EXIT_NOTHING, "no supported media files found in any media path")
    print(f"total: {totals['candidates']} candidates, {totals['entries']} entries, "
          f"{totals['reused']} reused, {totals['skipped']} skipped")
    return EXIT_OK


def _scan_tops(cfg: Config, refresh: bool, verbose: bool, tops: list,
               explicit: dict | None = None) -> dict:
    """Walk every top directory and publish its cache. The caller holds the
    cache-directory lock (§9a)."""

    # §9a: the scan ceiling is its own list, independent of what a renderer accepts.
    exts = cfg.scan.file_extensions
    totals = {"candidates": 0, "entries": 0, "reused": 0, "skipped": 0}

    # §9d: index every cache in the directory once per run, instead of re-reading
    # all of them for every top directory. Entries written later are folded back
    # in, so a nested top directory reuses what its parent just probed.
    cross = {}
    for name in os.listdir(cfg.scan.cache_dir):
        if not name.endswith(".cache"):
            continue
        full = os.path.join(cfg.scan.cache_dir, name)
        root = cache_root(full)
        if not root:
            continue
        for rel, item in read_cache(full).items():
            cross[path_key(os.path.join(root, rel))] = item

    pool = ThreadPoolExecutor(max_workers=cfg.scan.workers) if cfg.scan.workers > 1 else None
    try:
        for top in tops:
            path = cache_file(cfg.scan.cache_dir, top)
            selected = (explicit or {}).get(path_key(top))
            if selected is not None:
                # A file entry names exactly that file, not the folder:
                # probe only the named files; the cache keeps the rest.
                candidates = [p for p in selected
                              if os.path.isfile(p) and
                              os.path.splitext(p)[1].lower().lstrip('.') in exts]
            else:
                candidates = collect_candidates(top, cfg.scan.max_depth, exts)
            candidate_rels = [os.path.relpath(abspath, top) for abspath in candidates]
            entries = read_cache(path)
            recorded = cache_root(path)
            if entries and not recorded:
                warn(f"cache file {cache_file_name(path)} has no '# root=' header; ignoring existing entries")
                entries = {}
            elif recorded and path_key(recorded) != path_key(top):
                # Cache names carry the digest of their directory (§7), so this only
                # happens for a hand-edited or copied-in file. Its relpaths are relative
                # to the other root, so reusing them would emit paths that do not exist.
                warn(f"cache file {cache_file_name(path)} was written for {recorded}, not {top} "
                    "— deleting it and rescanning fixes it")
                entries = {}
            print(f"{cache_file_name(path)}: {len(candidates)} candidates, "
                  f"{len(entries)} existing entries")
            if not candidates:
                warn(f"no supported media files under {top}")
                totals["candidates"] += 0
                continue

            # Everything no cache already knows is probed in one batch (§9d). The
            # pool is shared by all top directories, but results are keyed by path
            # and consumed in candidate order, so the cache and its warnings are the
            # same as a serial scan.
            if refresh:
                to_probe = list(candidates)
            else:
                to_probe = [abspath for abspath, rel in zip(candidates, candidate_rels)
                            if rel not in entries and path_key(abspath) not in cross]
            probed = probe_batch(pool, cfg.ffprobe_path, to_probe,
                                 cache_file_name(path), verbose)

            cached_rels_by_key = {}
            if refresh:
                for cached_rel in entries:
                    cached_rels_by_key.setdefault(path_key(cached_rel), []).append(cached_rel)

            # Probe failures of this top directory accumulate and are removed
            # from the overlapping caches in one pass after the loop (§9d).
            failed = []
            new = reused = skipped = 0
            for abspath, rel in zip(candidates, candidate_rels):
                key = path_key(rel)
                item = None
                if not refresh:
                    if rel in entries:
                        item = entries[rel]
                        reused += 1
                    else:
                        item = cross.get(path_key(abspath))
                        if item is not None:
                            reused += 1
                if item is None:
                    result = probed[abspath]
                    if result is None:
                        warn(f"ffprobe could not determine dimensions: {abspath}")
                        skipped += 1
                        entries.pop(rel, None)
                        for cached_rel in cached_rels_by_key.pop(path_key(rel), ()):
                            entries.pop(cached_rel, None)
                        cross.pop(path_key(abspath), None)
                        failed.append(abspath)
                        if verbose:
                            print(f"SKIP  {abspath}")
                        continue
                    width, height, duration = result
                    # §8: a refresh keeps the weight the cache already holds.
                    # A case-only rename (or any re-spelling of the same file)
                    # presents the row under a new spelling: the exact row is
                    # gone, so the weight falls back to the first cached
                    # spelling of the same path - the row the user edited.
                    previous = entries.get(rel)
                    if previous is None:
                        for cached_rel in cached_rels_by_key.get(key, ()):
                            previous = entries.get(cached_rel)
                            if previous is not None:
                                break
                    weight = previous.weight if previous is not None else 0.5
                    item = MediaItem(rel, width, height, ratio_label(width, height), weight, duration)
                    new += 1
                    if verbose:
                        print(f"NEW   {abspath}  {width}x{height}")
                elif verbose:
                    print(f"CACHE {abspath}  {item.width}x{item.height}")
                entries[rel] = item
                # The refresh re-probed this file under this spelling: every
                # other cached spelling of the same path is the same file, so
                # drop the stale rows - otherwise a case-only rename leaves
                # the old row beside the new one. (The probe-failure path
                # above already pops the whole group.)
                for cached_rel in cached_rels_by_key.pop(key, ()):
                    if cached_rel != rel:
                        entries.pop(cached_rel, None)

            if to_probe and not verbose:
                sys.stdout.write("\r" + " " * 100 + "\r")
                sys.stdout.flush()

            # One invalidation pass for the whole batch: the cache directory is
            # walked once and each affected cache rewritten at most once, however
            # many probes failed (§9d).
            _invalidate_other_copies(cfg.scan.cache_dir, path, failed)

            # Write to a temp file and replace: an interrupt mid-write would otherwise
            # leave a truncated cache, and the cache is authoritative (§8).
            _write_cache_atomic(path, top, candidate_rels, entries)

            for rel, item in entries.items():
                cross[path_key(os.path.join(top, rel))] = item

            print(f"{cache_file_name(path)}: {len(candidates)} candidates, "
                f"{len(entries)} entries, {reused} reused, {skipped} skipped")
            totals["candidates"] += len(candidates)
            totals["entries"] += len(entries)
            totals["reused"] += reused
            totals["skipped"] += skipped
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)

    return totals
