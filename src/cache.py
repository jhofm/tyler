"""Cache files: naming and CSV rows (docs/tyler-spec.md §7, §8).

One file per top directory, `<normalize(top)>_<md5 of the resolved path>__media.cache`,
with the readable stem capped so the name fits one NTFS path component (§7).
Rows are quoted CSV — parse with `csv.reader`, never `line.split(",")`.
Scans that share a cache directory are serialised across processes by
`cache_dir_lock` (§9a).
"""
from __future__ import annotations

import contextlib
import csv
import errno
import hashlib
import os
import re
import sys
import time

from src.config import warn
from src.media import MediaItem, path_key

DIMS_RE = re.compile(r"^(\d+)x(\d+)$")
CACHE_FIELDS = 5
# NTFS accepts 255 characters in a path component. A cache file's basename is
# `<stem>_<md5>__media.cache`, and mode_scan.py writes it through `<basename>.tmp`, so
# the stem has to leave room for the temp suffix (4), the digest (32), the
# separator (1) and the suffix (13): 255 - 4 - 32 - 1 - 13 = 205.
STEM_MAX = 205


def normalize(path: str) -> str:
    """The readable part of a cache name, cut back to STEM_MAX characters.

    Truncation keeps the head of the stem; the md5 of the full path appended by
    cache_key() still separates roots that truncate to the same prefix (§7).
    """
    p = str(path).rstrip("\\/").lower().replace(":", "")
    s = "".join(c if ("a" <= c <= "z" or "0" <= c <= "9") else "_" for c in p)
    while "__" in s:
        s = s.replace("__", "_")
    return s.strip("_")[:STEM_MAX].rstrip("_")


def cache_key(path: str) -> str:
    canonical = os.path.abspath(os.path.expanduser(str(path))).rstrip("\\/")
    return f"{normalize(path)}_{hashlib.md5(path_key(canonical).encode('utf-8')).hexdigest()}"


def cache_file(cache_dir: str, top: str) -> str:
    """One cache file per top directory.

    The digest of the resolved path makes the name collision-proof: `D:\\a_b` and
    `D:\\a.b` both normalize to `a_b`, but hash differently (§7). Case is folded so
    `C:\\Media` and `C:\\media` still share one file. A deep root whose stem runs
    past STEM_MAX is truncated rather than overflowing the 255-character NTFS
    component limit.
    """
    return os.path.join(cache_dir, cache_key(top) + "__media.cache")


def cache_file_name(path: str) -> str:
    return os.path.basename(path)


# §9a: scans that share a cache directory are serialised across processes. The
# lock is an OS-level exclusive lock on one byte of `<cache_dir>/scan.lock`
# (msvcrt.locking): it conflicts across processes *and* across handles inside
# one process, and it is not re-entrant — a scan acquires it exactly once and
# never again while it is held.
LOCK_NAME = "scan.lock"
LOCK_WAIT_NOTICE_SECONDS = 5.0
# msvcrt.locking reports a conflicting byte-range lock as EACCES on Windows
# (the CRT's mapping of ERROR_LOCK_VIOLATION, verified against CPython);
# EDEADLOCK is the classic deadlock-class errno for the same call. Any other
# error - a filesystem that rejects byte-range locks, a bad descriptor - is
# not contention and surfaces at once (§9a).
LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLOCK})


@contextlib.contextmanager
def cache_dir_lock(cache_dir: str):
    """Exclusive lock on a cache directory, held across a whole scan (§9a).

    Every cache write in mode_scan.py — the ordinary publish of a top directory's
    cache and the invalidation of overlapping copies (§9d) — happens under
    this lock, so a concurrent scan can never read a cache and then replace
    it with a snapshot that discards rows the other scan just published.
    Readers (`run` mode) need no lock: each cache file is replaced atomically
    (§8), so a reader sees exactly one complete version of it.

    `cache_dir` must exist (scan creates it before locking). Waits while
    another scan holds the lock — a one-line notice on stderr after
    LOCK_WAIT_NOTICE_SECONDS; Ctrl+C interrupts the wait like any other point
    of a scan (§15 item 9). Only a conflicting lock is waited for: any other
    locking error (a filesystem that rejects byte-range locks, say) surfaces
    at once with the lock path instead of looking like a scan that never
    ends. The descriptor is closed even if the explicit unlock fails.
    """
    import msvcrt

    lock_path = os.path.join(cache_dir, LOCK_NAME)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        notified = False
        started = time.monotonic()
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError as e:
                if e.errno not in LOCK_CONTENTION_ERRNOS:
                    raise OSError(f"cannot take the {LOCK_NAME} lock on "
                                  f"{lock_path}: {e}") from e
                if not notified and time.monotonic() - started >= LOCK_WAIT_NOTICE_SECONDS:
                    notified = True
                    print(f"[scan] waiting for the {LOCK_NAME} lock in {cache_dir} "
                          "(another scan is running)", file=sys.stderr)
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass  # Closing the descriptor releases the lock regardless.
        os.close(fd)


def parse_row(row):
    """A CSV row -> (relpath, width, height, ratio, weight, duration), or None.

    An empty relpath is malformed: a cached file is always below the root.
    The relpath is returned normalised, so rows that differ only in spelling
    (`a.png` and `.\\a.png`) collapse to one entry instead of two.
    """
    if len(row) != CACHE_FIELDS or not row[0].strip():
        return None
    rel, dims, ratio, weight, duration = row
    normalized = os.path.normpath(rel)
    if (os.path.splitdrive(rel)[0] or normalized.startswith(("\\", "/"))
            or normalized in (os.curdir, os.pardir)
            or normalized.startswith(os.pardir + os.sep)):
        return None
    m = DIMS_RE.match(dims.strip())
    if not m:
        return None
    try:
        w, h = int(m.group(1)), int(m.group(2))
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    try:
        wt = 0.5 if weight.strip() == "" else float(weight)
    except ValueError:
        warn(f"unparseable weight {weight!r}, using 0.5: {','.join(row)}")
        wt = 0.5
    if not 0.0 <= wt <= 1.0:
        warn(f"weight {wt} outside [0,1], using 0.5: {','.join(row)}")
        wt = 0.5
    dur = None
    if duration.strip():
        try:
            dur = float(duration)
        except ValueError:
            dur = None
    return normalized, w, h, ratio.strip(), wt, dur


def format_row(rel: str, item: MediaItem) -> list:
    # Keep enough precision to read the same value back, without a trailing .0.
    duration = "" if item.duration is None else repr(item.duration).removesuffix(".0")
    weight = "" if item.weight == 0.5 else repr(item.weight).removesuffix(".0")
    return [rel, f"{item.width}x{item.height}", item.ratio, weight, duration]


def write_cache(path: str, root: str, order, entries: dict) -> None:
    """Whole-file write: header comments, then one CSV row per entry (§8).

    Every field is quoted, so a relpath containing a comma, a quote or a newline
    round-trips; csv doubles embedded quotes.
    """
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("# tyler-cache v1\n")
        f.write(f"# root={root}\n")
        writer = csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator="\n")
        emitted = set()
        for rel in order:
            if rel in entries and rel not in emitted:
                emitted.add(rel)
                writer.writerow(format_row(rel, entries[rel]))
        for rel, item in entries.items():
            if rel not in emitted:
                writer.writerow(format_row(rel, item))


def read_cache(path: str) -> dict:
    """relpath -> MediaItem, first duplicate wins."""
    entries = {}
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            # Header comments are raw text, not CSV rows: `# root=` may contain a
            # comma (a legal media-root character), which would otherwise parse as
            # a multi-field data row. Strip them before the csv parser sees them —
            # cache_root reads the header the same raw way.
            from itertools import dropwhile

            rows = list(csv.reader(dropwhile(lambda line: line.startswith("#"), f)))
    except FileNotFoundError:
        return entries          # no cache for this top directory yet
    except UnicodeDecodeError as e:
        warn(f"cache {cache_file_name(path)} is not UTF-8, reading no entries from it: {e}")
        return entries
    except csv.Error as e:
        # Content the CSV parser itself cannot handle (say, a field past the
        # module's size limit): one damaged file, not a reason to abort a scan.
        warn(f"cache {cache_file_name(path)} is damaged, reading no entries from it: {e}")
        return entries
    except OSError as e:
        warn(f"cannot read cache {path}: {e}")
        return entries
    for row in rows:
        if not row:
            continue
        parsed = parse_row(row)
        if parsed is None:
            warn(f"malformed cache line in {path}: {','.join(row)}")
            continue
        rel, w, h, ratio, weight, duration = parsed
        if rel in entries:
            warn(f"duplicate cache entry in {path}: {rel} (first wins)")
            continue
        entries[rel] = MediaItem(rel, w, h, ratio, weight, duration)
    return entries


def cache_root(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("# root="):
                    return line[len("# root="):].rstrip("\r\n")
                if not line.startswith("#"):
                    return None
    except UnicodeDecodeError as e:
        # A corrupt or binary cache is one bad file, not a reason to abort a scan
        # of unrelated media: it simply has no known root.
        warn(f"cache {cache_file_name(path)} is not UTF-8, ignoring it: {e}")
        return None
    except OSError:
        return None
    return None
