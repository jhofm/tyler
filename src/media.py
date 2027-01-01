"""The tile model and media-path resolution (docs/tyler-spec.md §9, §12).

`MediaItem` is both a cache row and a tile: the scan writes one per file, a
renderer's `group()` turns several of them into one tile (spec §13.2). `Rect` is a
tile's window, in work-area coordinates until `run` adds the work-area origin.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from math import gcd

from src.config import warn


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int


@dataclass
class MediaItem:
    """One tile. `path` is its first media file; `slides` are the rest of a
    slideshow playlist (empty for a single-media tile).

    `renderer` is the config type of the renderer that claimed the tile when it
    was built (§13.2). A grouped tile is not a file any more - its weight and
    duration are the group's sums - so the owner is carried with it instead of
    being re-derived from the tile's own fields.
    """
    path: str
    width: int
    height: int
    ratio: str
    weight: float
    duration: float | None
    slides: tuple = ()
    renderer: str = ""


def ratio_label(w: int, h: int) -> str:
    g = gcd(w, h)
    a, b = w // g, h // g
    if a <= 32 and b <= 32:
        return f"{a}:{b}"
    return f"{w / h:.2f}"


def path_key(path: str) -> str:
    """The key two paths are compared by: the OS's own case rule.

    Windows file names are case-insensitive, but NTFS does not case-fold:
    `Straße` and `Strasse` are two distinct names there, while Unicode
    `casefold()` merges them (ß -> ss). Keying on casefold would silently
    deduplicate two configured directories, drop a pool file, or reuse
    another file's cached row. `os.path.normcase` is the comparison the
    file system itself makes — lower-case on Windows, identity on POSIX,
    where paths are case-sensitive. It normalises case only, so pass
    paths that are already absolute for a complete comparison.
    """
    return os.path.normcase(path)


def top_dirs(paths: list) -> list:
    """Resolved absolute top directories, deduplicated by `path_key` (the OS's
    own case rule, not Unicode case-folding).

    An entry that exists as a directory is its own top directory; an entry that
    exists as a *file* uses its containing directory. An entry that does not exist
    at all is skipped — its parent is never scanned. A file entry names exactly
    that one file, not the whole directory: `explicit_by_top` keeps the
    distinction, so a run started from named files tiles only those files.
    """
    tops, seen = [], set()
    for raw in paths:
        p = os.path.abspath(os.path.expanduser(raw))
        if os.path.isdir(p):
            top = p
        elif os.path.isfile(p):
            top = os.path.dirname(p)
        else:
            warn(f"media path does not exist, skipping: {raw}")
            continue
        key = path_key(top)
        if key in seen:
            continue
        seen.add(key)
        tops.append(top)
    return tops


def explicit_by_top(paths: list) -> dict:
    """The file entries named explicitly, grouped by their top directory.

    Maps `path_key(top)` to the absolute paths of the entries that exist as
    files, in `paths` order. A top directory named as a directory entry itself
    is unrestricted (absent from the map): it walks whole, as before. When a
    directory and a file inside it are both named, the directory wins, so the
    top is unrestricted. A top whose entries are only files restricts the
    scan and the run pool to exactly those files — sending one or more media
    files to `tyler run` tiles only those files, never the rest of the folder.
    """
    unrestricted, files, seen_files = set(), {}, set()
    for raw in paths:
        p = os.path.abspath(os.path.expanduser(raw))
        key = path_key(p)
        if os.path.isdir(p):
            unrestricted.add(key)
        elif os.path.isfile(p) and key not in seen_files:
            seen_files.add(key)
            files.setdefault(path_key(os.path.dirname(p)), []).append(p)
    for key in unrestricted:
        files.pop(key, None)
    return files
