"""Run mode (docs/tyler-spec.md §10, §12, §13): read the caches, turn files into tiles,
pick n of them, pack the work area and launch one borderless window per tile.

A run started from file entries tiles only those files, never the rest of
their folder (`explicit_by_top`); a directory entry tiles the whole folder.

Nothing here probes media: the pool comes from the cache files `scan` wrote (§8).
"""
from __future__ import annotations

from collections import Counter, deque

import ctypes
from ctypes import wintypes
import os
import random
import signal
import subprocess
import sys
import threading
import time

from src.cache import cache_file, cache_file_name, cache_root, read_cache
from src.config import (
    LAYOUTS,
    RENDERERS,
    Config,
    ConfigError,
    EXIT_BINARY,
    EXIT_NOTHING,
    EXIT_OK,
    EXIT_RUNTIME,
    fail,
    load_plugin,
    renderer_for,
    require_on_path,
    warn,
)
from src.exit_hook import (STOP_DEADLINE, KeyboardHook, KeyDispatch, VK_DOWN,
                           VK_ESCAPE, VK_LEFT, VK_Q, VK_RIGHT, VK_SPACE, VK_UP)
from src.media import MediaItem, Rect, explicit_by_top, path_key, top_dirs
from src.mpv_messenger import MpvMessenger
from src.tiles import TileRegistry

# Measured with GetWindowRect on real mpv launches: Windows refuses a window
# narrower than 136 px or shorter than 39 px and silently enlarges it, which would
# put a tile's window across its neighbour's rect.
MIN_WINDOW_WIDTH = 136
MIN_WINDOW_HEIGHT = 39
MAX_FAILURES = 100
POLL_SECONDS = 1.0

# §12d (SPACE relayout): how many fresh samples to take looking for a layout that
# differs from the one on screen, and how long to wait for a newly launched mpv
# to create its window.
RELAYOUT_ATTEMPTS = 10
WINDOW_TIMEOUT = 10.0

# §12e: LEFT/RIGHT step every seekable tile's play position by the current
# seek interval, in whichever direction the key points. UP/DOWN move the
# interval along this ladder (default 1 %); LEFT/RIGHT use the interval
# in force at the moment of the press.
SEEK_INTERVALS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)


def seek_interval_after(index: int, delta: int) -> int:
    """The interval index after an UP (`+1`) or DOWN (`-1`) press (§12e).

    Steps along `SEEK_INTERVALS`, capped at both ends: UP at 32 % stays
    at 32 %, DOWN at 1 % stays at 1 %.
    """
    return max(0, min(len(SEEK_INTERVALS) - 1, index + delta))


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_int), ("rcMonitor", RECT),
                ("rcWork", RECT), ("dwFlags", ctypes.c_int)]


def _configure_user32(user32):
    """Set the Win32 signatures ctypes cannot infer, especially HWND returns."""
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = ctypes.c_bool
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.GetWindowRect.restype = ctypes.c_bool
    return user32


def _fallback_work_area(user32, W: int, H: int):
    """Primary screen size minus the taskbar when GetMonitorInfo fails."""
    ox = oy = 0
    tray = user32.FindWindowW("Shell_TrayWnd", None)
    if tray:
        bar = RECT()
        if user32.GetWindowRect(ctypes.c_void_p(tray), ctypes.byref(bar)):
            if bar.top > 0 and bar.bottom == H:          # taskbar along the bottom
                H = bar.top
            elif bar.top == 0 and bar.bottom < H:        # taskbar along the top
                oy = bar.bottom
                H -= bar.bottom
            elif bar.left > 0 and bar.right == W:        # taskbar along the right
                W = bar.left
            elif bar.left == 0 and bar.right < W:        # taskbar along the left
                ox = bar.right
                W -= bar.right
    if W < 2 or H < 2:
        fail(EXIT_NOTHING, f"degenerate work area {W}x{H}")
    return W, H, ox, oy


def work_area():
    """(width, height, origin_x, origin_y) of the primary monitor's work area.

    The origin is the top-left of the work area in absolute screen pixels, which
    is not always (0, 0): a taskbar docked left or top shifts it.
    """
    user32 = _configure_user32(ctypes.windll.user32)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = ctypes.c_bool
    primary = user32.MonitorFromPoint(wintypes.POINT(0, 0), 1)  # MONITOR_DEFAULTTOPRIMARY
    # byref is required: without it ctypes copies the struct and the fill is lost.
    if primary and user32.GetMonitorInfoW(ctypes.c_void_p(primary), ctypes.byref(mi)):
        W = mi.rcWork.right - mi.rcWork.left
        H = mi.rcWork.bottom - mi.rcWork.top
        if W >= 2 and H >= 2:
            return W, H, mi.rcWork.left, mi.rcWork.top

    # Some display drivers report an empty work rectangle. Fall back to the
    # primary screen size minus the taskbar, so tiles still avoid it.
    W = user32.GetSystemMetrics(0)   # SM_CXSCREEN
    H = user32.GetSystemMetrics(1)   # SM_CYSCREEN
    if W < 2 or H < 2:
        fail(EXIT_NOTHING, "cannot read the primary monitor's work area")
    warn("GetMonitorInfo returned an empty work area; using screen size minus the taskbar")
    return _fallback_work_area(user32, W, H)


# --- Window z-order control for the SPACE relayout (§12d) --------------------
#
# A relayout launches new tiles while the old ones are still up, and both pack the
# same work area, so a window created at its rect would appear on top of a live
# old tile's - and a replacement that later fails would flash above the old
# layout before rollback. New tiles therefore launch at the staging corner
# (off any real desktop; mpv clamps --geometry to the coordinate limit), are
# parked at the bottom (HWND_BOTTOM) while they come up, and only once every
# replacement window is up does one move pass (_move_window) put them on their
# rects; they are then raised together (TOPMOST -> NOTOPMOST; see
# set_window_zorder) before the old tiles are stopped.
#
# Windows are located by the process that owns them (GetWindowThreadProcessId),
# never by title: during a relayout a new tile's title (tyler-<x>x<y>) can equal a
# live old tile's, so a title lookup is ambiguous.

HWND_BOTTOM = 1
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
# Desktop-shell windows that are always at the bottom of the z-order; they never
# cover a tile, so the "is this tile covered" check ignores them.
_SHELL_TITLES = ("Progman", "WorkerW")
# Raising a new tile's window can be undone while its mpv process is still
# initialising (SetWindowPos reports success but the window stays parked), so the
# swap verifies each window actually reached the top and re-raises it if not.
RELAYOUT_RAISE_ATTEMPTS = 40
RELAYOUT_RAISE_SETTLE = 0.1
_EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
# A PRIVATE user32 instance. argtypes set on the shared ctypes.windll.user32 would
# leak to every other user of that instance in the process: the functional suite's
# tile driver enumerates windows through the shared instance with its own CFUNCTYPE
# callback, and a WINFUNCTYPE argtype set here would make those calls raise
# ArgumentError. A fresh WinDLL instance keeps the signatures local (§12d).
_user32 = ctypes.WinDLL("user32", use_last_error=True)
# kernel32 for GetConsoleWindow (§12d): the console window that tyler runs in
# must stay behind the tiles, so the relayout sinks it explicitly.
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetConsoleWindow.restype = ctypes.c_void_p
# GetWindowLongPtrW is the 64-bit-correct window-long reader; the Win32 docs
# require it on 64-bit and it never truncates. GetWindowLongW is the fallback for
# a (theoretical) 32-bit build where the Ptr form is absent.
_GetWindowLongPtrW = getattr(_user32, "GetWindowLongPtrW", _user32.GetWindowLongW)


# The screen rectangle GetWindowRect reports, and the rule that decides
# whether a window seen above a tile actually hides it: two rectangles block
# each other only where they share area, not where they merely touch an edge
# (adjacent tiles share edges by construction, §10.5).
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _rects_overlap(a, b) -> bool:
    return not (a.right <= b.left or b.right <= a.left
                or a.bottom <= b.top or b.bottom <= a.top)


def _configure_window32():
    """Signatures for the window-enumeration and z-order calls, set once on the
    private instance. The work-area calls are configured separately, on the
    shared instance, by _configure_user32.

    ctypes defaults both arguments and returns to 32-bit c_int, which truncates
    pointer-sized HWND/HANDLE values on 64-bit Windows - a truncated handle is a
    different window, or none at all. Every function that carries a handle gets
    an explicit pointer-sized argtype and restype here.
    """
    u = _user32
    # Window enumeration and z-order (the SPACE relayout, §12d).
    u.EnumWindows.argtypes = [_EnumWindowsProc, ctypes.c_void_p]
    u.EnumWindows.restype = wintypes.BOOL
    u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_ulong)]
    u.GetWindowThreadProcessId.restype = ctypes.c_ulong
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u.IsWindowVisible.restype = wintypes.BOOL
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    u.GetWindowRect.restype = wintypes.BOOL
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
    u.SetWindowPos.restype = wintypes.BOOL
    u.GetParent.argtypes = [wintypes.HWND]
    u.GetParent.restype = wintypes.HWND
    u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u.GetWindowTextLengthW.restype = ctypes.c_int
    u.GetWindowTextW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    _GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _GetWindowLongPtrW.restype = ctypes.c_ssize_t
    return u


_configure_window32()


def find_window_by_pid(pid: int):
    """The HWND of the first visible top-level window owned by `pid`, or None."""
    found = []

    def _proc(hwnd, _lparam):
        owner = ctypes.c_ulong(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and _user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True  # keep enumerating; a tile normally has exactly one window

    _user32.EnumWindows(_EnumWindowsProc(_proc), None)
    return found[0] if found else None


def wait_for_window(pid: int, timeout: float, cancel=None):
    """Poll `find_window_by_pid` until the process owns a visible window.

    `cancel`, when given, is polled before every probe: a stop request ends
    the wait early with None, so a relayout's staging cannot hold shutdown
    for the full WINDOW_TIMEOUT per tile (§12d).
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel is not None and cancel():
            return None
        hwnd = find_window_by_pid(pid)
        if hwnd:
            return hwnd
        time.sleep(0.05)
    return None


def set_window_zorder(hwnd, to_front: bool) -> bool:
    """Raise (`to_front`) or lower a window in the z-order without activating it.

    Raising goes TOPMOST -> NOTOPMOST, not a single HWND_TOP call: Windows
    silently ignores an HWND_TOP move that would place a window above the
    current foreground window — SetWindowPos still returns True. Measured
    during a §12d relayout: 200 of 201 raises no-oped and only the one tile
    whose window held the foreground actually moved. TOPMOST is never vetoed,
    and the follow-up NOTOPMOST drops the style again, leaving the window at
    the top of the normal band — the HWND_TOP outcome we want, without
    topmost semantics and without touching the foreground.
    """
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    if not to_front:
        return bool(_user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, flags))
    if not _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags):
        return False
    return bool(_user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags))


def _console_window():
    """The top-level window of the console tyler runs in, or None.

    `GetConsoleWindow` returns the console host's window, which in a
    terminal host (Windows Terminal) is a child of the visible hosting
    window; walk `GetParent` up to the top-level window, whose z-order
    is what covers (or hides behind) the tiles. A run with no console
    window (pythonw) has nothing to sink.
    """
    hwnd = _kernel32.GetConsoleWindow()
    if not hwnd:
        return None
    while True:
        parent = _user32.GetParent(hwnd)
        if not parent or parent == hwnd:
            return hwnd
        hwnd = parent


def _sink_console() -> bool:
    """Drop the console window to the bottom of the z-order, unfocused.

    When a tile window closes, Windows promotes the next window in the
    z-order to foreground — and activating a window raises it to the top
    of the normal band. If the console window is next in line, that
    promotion puts it *above* the new tiles, covering them: the relayout
    race (§12d). Sinking the console after the raise and again after
    the old tiles retire puts it below every tile, and once every old
    window is gone nothing can promote it again, so it stays behind.
    """
    hwnd = _console_window()
    if not hwnd:
        return False
    return bool(_user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0,
                                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))


def _move_window(hwnd, rect) -> bool:
    """Move and size a window onto `rect`, keeping its z-order and the foreground.

    The reveal half of the relayout staging (§12d): each replacement window
    comes up at the staging corner, and once every one of them is up and
    parked this puts it on its rect. SWP_NOZORDER keeps the staging park -
    the raise swap still happens, in one pass - and SWP_NOACTIVATE keeps the
    user's focus where it is.
    """
    return bool(_user32.SetWindowPos(hwnd, HWND_NOTOPMOST, rect.x, rect.y,
                                     rect.w, rect.h, SWP_NOZORDER | SWP_NOACTIVATE))


def _window_title(hwnd) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _tile_is_covered(pid: int, registry) -> bool:
    """True while a window that hides this tile's window sits above it.

    EnumWindows walks the z-order top to bottom, so every window seen before
    the tile's own is above it, and the tile's window is recognised by its
    process id inside this one walk - no separate target lookup. The desktop
    shell and always-on-top windows do not hide a tile (a topmost window is
    the user's deliberate choice); any other visible top-level window above
    the tile means it is not really on screen.

    Another window of this run (the registry's pids: old and new alike) hides
    the target only where their rectangles overlap: during a relayout a
    replacement parked below a still-running old tile is really hidden by it -
    retiring the old layout on top of it would strand the replacement - while
    a tile elsewhere on the screen is not (§12d). Overlapping run-mate windows
    above the target therefore count as blockers, and the raise loop keeps
    retrying until the replacement sits above every one of them.
    """
    tyler_pids = registry.pids()
    state = {"covered": False, "done": False, "target": None, "run_above": []}

    def _proc(hwnd, _lparam):
        # EnumWindows hands this callback a plain int. Every _user32 call below
        # declares a pointer-sized HWND argtype, so the int becomes a 64-bit
        # handle there. Hand-wrapping it in c_void_p would be the mistake that
        # broke this check before: c_void_p(c_void_p(...)) raises TypeError,
        # ctypes swallows it per window, and the enumeration then reported every
        # tile as uncovered even while it sat at the bottom of the z-order.
        if state["done"]:
            return False
        if not _user32.IsWindowVisible(hwnd) or _user32.GetParent(hwnd):
            return True
        owner = ctypes.c_ulong(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            # The tile's own window: everything seen before it is above it.
            state["done"] = True
            state["target"] = hwnd
            return False
        if owner.value in tyler_pids:
            # Another window of this run - a retiring old tile or a sibling new
            # tile. A blocker only where it overlaps the target; the verdict is
            # decided after the walk, once the target's rectangle is known.
            state["run_above"].append(hwnd)
            return True
        title = _window_title(hwnd)
        ex = _GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        if any(s in title for s in _SHELL_TITLES):
            return True
        if ex & WS_EX_TOPMOST:
            return True
        state["covered"] = True
        return False

    _user32.EnumWindows(_EnumWindowsProc(_proc), None)
    if not state["done"]:
        # A window that vanished mid-check cannot be verified on screen: treat
        # it as covered so the retry loop keeps trying instead of declaring
        # success.
        return True
    target = _RECT()
    if not _user32.GetWindowRect(state["target"], ctypes.byref(target)):
        return True
    for hwnd in state["run_above"]:
        other = _RECT()
        if _user32.GetWindowRect(hwnd, ctypes.byref(other)) \
                and _rects_overlap(target, other):
            return True
    return state["covered"]


def _raise_new_tiles(new_tiles, registry, cancel=None) -> bool:
    """Raise every new tile's window to the top, verifying it stuck.

    Each raise can still be undone after the fact — a window stacked above the
    foreground can settle back down while its mpv is still initialising — and
    one pass proves nothing about what ends up above the tiles. Re-raise and
    re-check until no tile is covered any more, or the attempts run out. (The
    raise itself is TOPMOST -> NOTOPMOST; see set_window_zorder for why a
    plain HWND_TOP is silently ignored.) A `cancel` predicate, when given, is
    polled at the top of every attempt: a stop request ends the retry loop
    early with False, so the raise cannot hold shutdown behind its retries
    (§12d).
    """
    pending = list(new_tiles)
    for _ in range(RELAYOUT_RAISE_ATTEMPTS):
        if cancel is not None and cancel():
            return False
        for t in pending:
            hwnd = find_window_by_pid(t["proc"].pid)
            if hwnd is not None:
                set_window_zorder(hwnd, to_front=True)
        time.sleep(RELAYOUT_RAISE_SETTLE)
        still = [t for t in new_tiles if _tile_is_covered(t["proc"].pid, registry)]
        if not still:
            return True
        pending = still
    return False


def layout_signature(pairs) -> list:
    """A comparable fingerprint of a layout: sorted (rect, media) pairs.

    Two layouts are the same iff their fingerprints are equal. Positions are in
    absolute screen pixels so a relayout candidate and the tiles on screen are
    compared in one coordinate space (§12d).
    """
    return sorted((r.x, r.y, r.w, r.h, item.path) for r, item in pairs)


def rects_valid(rects, W: int, H: int, n: int):
    """`validate_rects` for the relayout: return Rects, or None if unusable.

    The startup path treats a malformed layout as fatal (exit 3); a relayout must
    not be able to kill the run, so a bad packing is simply rejected and the search
    tries another sample. Mirrors validate_rects' invariants without the fail().
    """
    if not isinstance(rects, (list, tuple)) or not rects or len(rects) != n:
        return None
    out = []
    for r in rects:
        if isinstance(r, Rect):
            x, y, w, h = r.x, r.y, r.w, r.h
        elif isinstance(r, (list, tuple)) and len(r) == 4:
            x, y, w, h = r
        else:
            return None
        if not all(isinstance(v, int) for v in (x, y, w, h)):
            return None
        if w < 1 or h < 1 or x < 0 or y < 0 or x + w > W or y + h > H:
            return None
        if W >= MIN_WINDOW_WIDTH and w < MIN_WINDOW_WIDTH:
            return None
        if H >= MIN_WINDOW_HEIGHT and h < MIN_WINDOW_HEIGHT:
            return None
        out.append(Rect(x, y, w, h))
    for i in range(len(out)):
        a = out[i]
        for j in range(i + 1, len(out)):
            b = out[j]
            if a.x < b.x + b.w and b.x < a.x + a.w and a.y < b.y + b.h and b.y < a.y + a.h:
                return None
    return out


def load_pool(cfg: Config, tops: list, renderers: dict,
              explicit: dict | None = None) -> list:
    """Every cached file a renderer will play, as tiles.

    A row whose file has since been deleted is dropped here, not from the cache:
    the row keeps its edited weight (§8) so rescanning a restored file reuses it.
    """
    pool, seen = [], set()
    missing, unusable = [], []
    for top in tops:
        path = cache_file(cfg.scan.cache_dir, top)
        if not os.path.isfile(path):
            warn(f"no cache for {top} — run scan first ({path})")
            continue
        root = cache_root(path)
        if not root:
            fail(EXIT_NOTHING, f"cache {cache_file_name(path)} has no '# root=' header")
        if path_key(os.path.abspath(root)) != path_key(os.path.abspath(top)):
            fail(EXIT_NOTHING,
                f"cache {cache_file_name(path)} was written for {root}, not {top}")
        entries = read_cache(path)
        if not entries:
            warn(f"cache {path} contains no usable lines")
            continue
        selected = (explicit or {}).get(path_key(top))
        selected_keys = None if selected is None else {path_key(p) for p in selected}
        for rel, item in entries.items():
            abspath = os.path.join(root, rel)
            key = path_key(abspath)
            if selected_keys is not None and key not in selected_keys:
                continue  # a file entry names only itself, not the folder
            if key in seen:
                warn(f"duplicate media across caches, keeping first: {abspath}")
                continue
            # §13: a cached file is only usable if some renderer claims its
            # extension *and* accepts the file itself (a single-frame GIF is
            # declined by mpv-video, §13.3). claims() inspects the file, and
            # a cache row's path is relative to the media root - resolved
            # against the shell's working directory it would point at a
            # different file (or none), so the dispatch sees the absolute
            # path the tile will play.
            absolute = MediaItem(abspath, item.width, item.height, item.ratio,
                                 item.weight, item.duration, item.slides)
            if not os.path.isfile(abspath):
                missing.append(abspath)
                continue
            entry = renderer_for(cfg, absolute, renderers)
            if entry is None:
                unusable.append(abspath)
                continue
            seen.add(key)
            absolute.renderer = entry.type
            pool.append(absolute)
    if unusable:
        warn(f"{len(unusable)} cached file(s) no renderer will play — extension claimed "
            f"but declined, or not claimed at all, skipped: "
            f"{', '.join(os.path.basename(i) for i in unusable[:5])}"
            + (f" (+{len(unusable) - 5} more)" if len(unusable) > 5 else ""))
    if missing:
        warn(f"{len(missing)} cached file(s) no longer exist, skipped: "
            f"{', '.join(os.path.basename(i) for i in missing[:5])}"
            + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""))
    if not pool:
        fail(EXIT_NOTHING, "no usable cache entries: run scan first")
    return pool


def renderer_instances(cfg: Config) -> dict:
    """Instantiate every configured renderer, bound to its own config options."""
    instances = {}
    for entry in cfg.renderers:
        renderer = load_plugin(RENDERERS, entry.type, "Renderer", "renderer")
        renderer.options = entry.options
        instances[entry.type] = renderer
    return instances


def tile_ipc(renderer, tile_id: str):
    """The tile's IPC client, or None for a renderer with no pipe (§12b).

    Only mpv-based renderers expose `ipc`; a plugin that launches something else
    is stopped through its own `terminate` alone. `tile_id` is the registry's
    per-instance id (§12d), so the client addresses the same pipe the renderer
    opened the tile with.
    """
    make = getattr(renderer, "ipc", None)
    return make(tile_id) if make is not None else None


def tile_from_group(group: list, renderer_type: str = "") -> MediaItem:
    """One tile per group.

    The biggest slide leads the playlist and defines the tile's ratio, so `path`
    and `width`/`height` always describe the same file. The tile keeps the renderer
    that built it: `claims()` sees a group's summed weight and duration, which can
    differ from every file in it (§13.2).
    """
    head = max(group, key=lambda item: (item.width * item.height, item.path))
    slides = [item.path for item in group if item is not head]
    durations = [item.duration for item in group if item.duration]
    return MediaItem(
        head.path, head.width, head.height, head.ratio,
        sum(item.weight for item in group),
        sum(durations) if durations else None,
        tuple(slides),
        renderer_type,
    )


def tile_owner(cfg: Config, item: MediaItem, renderers: dict):
    """The config entry that owns a tile.

    `load_pool` records the claiming renderer on every tile (§13.2). An item built
    outside the pool has no recorded owner, so it is matched by extension and
    `claims()` exactly as a cached file is.
    """
    if item.renderer:
        for entry in cfg.renderers:
            if entry.type == item.renderer:
                return entry
    return renderer_for(cfg, item, renderers)


def tile_renderer(cfg: Config, item: MediaItem, renderers: dict):
    """The renderer instance that owns a tile.

    A grouped tile is not one of its files: re-running `renderer_for()` on it can
    make `claims()` decline a tile the renderer happily built, which would either
    raise or hand the playlist to a different renderer (§13.2, §13.3).
    """
    renderer = renderers.get(item.renderer)
    if renderer is not None:
        return renderer
    entry = tile_owner(cfg, item, renderers)
    return renderers[entry.type] if entry is not None else None


def build_tiles(cfg: Config, renderers: dict, media: list) -> list:
    """Turn cached media into tile-sized items (spec §13.2).

    Each renderer groups the files it claims; groups are disjoint partitions of
    `media`, so a tile's first path identifies it uniquely. A renderer without a
    `group()` method gets one tile per file. Every tile records the renderer that
    claimed it, which is what launch and relaunch use (§13.2).
    """
    tiles = []
    for entry in cfg.renderers:
        claimed = [item for item in media if tile_owner(cfg, item, renderers) is entry]
        if not claimed:
            continue
        renderer = renderers[entry.type]
        groups = renderer.group(claimed) if hasattr(renderer, "group") else [[i] for i in claimed]
        for group in groups:
            if group:
                tiles.append(tile_from_group(group, entry.type))
    return tiles


def tile_label(item: MediaItem) -> str:
    if item.slides:
        return f"{item.path}   [slideshow of {len(item.slides) + 1} slides]"
    return item.path


def pick_count(pool: list, tile_min: int, tile_max: int) -> int:
    """Draw the tile count (§10.3): random in [tile_min, tile_max], never clamped
    to the pool - a tileset smaller than tile-min keeps the drawn count, and the
    missing tiles are filled with repeats (§10.4)."""
    if not pool:
        fail(EXIT_NOTHING,
            "nothing to place: no scanned file ended up in a tile "
            "(check scan.file-extensions and the renderers' min-images)")
    n = random.randint(tile_min, tile_max)
    if n < 1:
        fail(EXIT_NOTHING, "tile count resolved to zero")
    return n


def select(pool: list, n: int) -> list:
    """Weighted sample of `n` tiles (§10.4).

    Draws are weighted sampling without replacement, so while unused items
    remain every pick is distinct. When the pool runs dry (`n` above
    `len(pool)`: the tileset is smaller than the drawn tile count) each
    further pick starts a fresh weighted pass over the whole pool and items
    repeat; the first pass is a permutation of the pool, so every file plays
    at least once however large `n` is.
    """
    remaining = list(pool)
    selected = []
    for _ in range(n):
        if not remaining:
            remaining = list(pool)
        total = sum(item.weight for item in remaining)
        if total <= 0:
            pick = random.choice(remaining)
        else:
            r = random.uniform(0, total)
            pick = remaining[-1]
            for item in remaining:
                r -= item.weight
                if r <= 0:
                    pick = item
                    break
        selected.append(pick)
        remaining.remove(pick)
    return selected


def validate_rects(rects, W: int, H: int, n: int) -> list:
    if not isinstance(rects, (list, tuple)):
        fail(EXIT_NOTHING,
            f"layout returned {type(rects).__name__}, not a list or tuple of rects")
    if not rects or len(rects) != n:
        fail(EXIT_NOTHING, f"layout returned {len(rects)} rects for {n} tiles")
    out = []
    for r in rects:
        if isinstance(r, Rect):
            x, y, w, h = r.x, r.y, r.w, r.h
        elif isinstance(r, (list, tuple)) and len(r) == 4:
            x, y, w, h = r
        else:
            fail(EXIT_NOTHING, f"layout returned a malformed rect: {r!r}")
        if not all(isinstance(v, int) for v in (x, y, w, h)):
            fail(EXIT_NOTHING, f"layout returned non-integer rect: {(x, y, w, h)}")
        if w < 1 or h < 1 or x < 0 or y < 0 or x + w > W or y + h > H:
            fail(EXIT_NOTHING, f"layout rect out of the work area: {(x, y, w, h)}")
        if W >= MIN_WINDOW_WIDTH and w < MIN_WINDOW_WIDTH:
            fail(EXIT_NOTHING,
                f"layout rect {(x, y, w, h)} is narrower than the {MIN_WINDOW_WIDTH} px "
                f"Windows window minimum, so its window would overlap a neighbour")
        if H >= MIN_WINDOW_HEIGHT and h < MIN_WINDOW_HEIGHT:
            fail(EXIT_NOTHING,
                f"layout rect {(x, y, w, h)} is shorter than the {MIN_WINDOW_HEIGHT} px "
                f"Windows window minimum")
        out.append(Rect(x, y, w, h))
    for i in range(len(out)):
        a = out[i]
        for j in range(i + 1, len(out)):
            b = out[j]
            if a.x < b.x + b.w and b.x < a.x + a.w and a.y < b.y + b.h and b.y < a.y + a.h:
                fail(EXIT_NOTHING, f"layout rects overlap: {(a.x, a.y, a.w, a.h)} and {(b.x, b.y, b.w, b.h)}")
    return out


def strict_aspect_pass(rects, selected, pool) -> None:
    """Swap a sampled item for an unused pool item that matches its rect exactly.

    `used` counts how many rects hold each path, because a repeated tileset
    (§10.4) can place one file in several rects: a file stays used - and out
    of the swap search - until every rect holding it is swapped away, so the
    pass never adds a second placement of a file another tile still holds.
    """
    used = Counter(item.path for item in selected)
    order = {item.path: i for i, item in enumerate(pool)}
    for index in sorted(range(len(rects)), key=lambda k: (rects[k].y, rects[k].x)):
        rect, item = rects[index], selected[index]
        if rect.w * item.height == rect.h * item.width:
            continue
        best = None
        for candidate in pool:
            if used[candidate.path] > 0:
                continue
            if rect.w * candidate.height == rect.h * candidate.width:
                if best is None or (candidate.weight, -order[candidate.path]) > (best.weight, -order[best.path]):
                    best = candidate
        if best is not None:
            used[item.path] -= 1
            used[best.path] += 1
            selected[index] = best


def layout_summary(layout_name: str, rects, items, W: int, H: int) -> str:
    area = sum(r.w * r.h for r in rects)
    min_side = min(min(r.w, r.h) for r in rects)
    dev = 0.0
    for r, item in zip(rects, items):
        target = item.width / item.height
        dev = max(dev, abs(r.w / r.h - target) / target)
    return (f"layout {layout_name}  coverage {area / (W * H) * 100:.1f}%  "
            f"tiles {len(rects)}  min side {min_side}  max ratio deviation {dev * 100:.2f}%")


def run(cfg: Config, dry_run: bool, verbose: bool, seed: int | None) -> int:
    # §2: mpv is not a config key — it must be on PATH. Resolved here so any entry
    # point (CLI or in-process caller) has it.
    cfg.mpv_path = require_on_path("mpv", "run")
    if seed is not None:
        random.seed(seed)

    tops = top_dirs(cfg.media_paths)
    if not tops:
        fail(EXIT_NOTHING, "no existing media-paths entry to use")

    # The plugins are needed before the pool is built: claiming a file is extension
    # plus the renderer's own `claims()` (§13.3).
    try:
        layout = load_plugin(LAYOUTS, cfg.layout.type, "Layout", "layout")
        renderers = renderer_instances(cfg)
    except ConfigError as e:
        fail(e.code, str(e))

    media = load_pool(cfg, tops, renderers, explicit_by_top(cfg.media_paths))
    # §13.2: images sharing an aspect ratio become one slideshow tile before the
    # layout counts tiles.
    pool = build_tiles(cfg, renderers, media)

    W, H, ox, oy = work_area()
    if W < 2 or H < 2:
        fail(EXIT_NOTHING, f"degenerate work area {W}x{H}")

    n = pick_count(pool, cfg.layout.tile_min, cfg.layout.tile_max)
    if n > W * H:
        fail(EXIT_NOTHING, f"cannot place {n} tiles in a {W}x{H} work area")

    selected = select(pool, n)
    # pack pairs rect k with item k, so core fixes the item order first (§10.5).
    selected.sort(key=lambda item: (item.width / item.height, item.path), reverse=True)
    try:
        rects = layout.plan(W, H, selected, cfg)
    except Exception as e:
        fail(EXIT_NOTHING,
            f"layout {cfg.layout.type!r} could not pack {n} tiles into {W}x{H}: {e}")
    rects = validate_rects(rects, W, H, n)
    strict_aspect_pass(rects, selected, pool)
    # layouts work in work-area space; --geometry takes absolute screen pixels.
    rects = [Rect(r.x + ox, r.y + oy, r.w, r.h) for r in rects]

    # The registry is the single source of truth for spawned instances (§12d):
    # every tile draws its id here - before Popen - so its IPC pipe, its playlist
    # and its lifecycle state all hang off one key.
    registry = TileRegistry()

    if dry_run:
        print(layout_summary(cfg.layout.type, rects, selected, W, H))
        for num, (rect, item) in enumerate(
            sorted(zip(rects, selected), key=lambda t: (t[0].y, t[0].x)), 1
        ):
            exact = "exact" if rect.w * item.height == rect.h * item.width else "letterbox"
            print(f"tile {num}: {rect.w}x{rect.h}+{rect.x}+{rect.y}   {item.ratio} {exact}   "
                  f"{tile_label(item)}")
            # list2cmdline, not " ".join: an argument containing a space is one
            # argument, and --dry-run promises the exact command line (§11). The
            # pipe name carries a freshly drawn id, as a real launch would get.
            print("  " + subprocess.list2cmdline(
                tile_renderer(cfg, item, renderers).command(
                    item, rect, cfg, registry.register())))
        return EXIT_OK

    # §12a: ESC and Q close every tile from any window. The hook is installed before the
    # first tile launches so a keystroke is swallowed from the start - if it were
    # installed later, the keys pressed during launch would fall through to whatever
    # window has focus, which is normally the terminal. `KeyboardHook` installs the
    # hook on its own thread and pumps there, so the callback runs without help
    # from this loop.
    dispatch = KeyDispatch()
    messenger = MpvMessenger(dispatch)
    hook = KeyboardHook(dispatch)
    stop_requested = False
    # Monotonic seconds of the first stop request, stamped once. The shutdown
    # measures its ~5 s target (§15 item 9) from this, not from the moment it
    # runs: a press that lands while a relayout is retiring or a rollback is
    # discarding still gets the full window instead of whatever is left.
    stop_requested_at = None
    stopped = False

    def request_stop():
        """Raise the stop flag and stamp when the request landed, once."""
        nonlocal stop_requested, stop_requested_at
        if not stop_requested:
            stop_requested_at = time.monotonic()
        stop_requested = True

    def on_stop_key(event, d):
        request_stop()

    def shutdown():
        """Stop every tracked tile once; SIGINT, a failed launch, and finally all reach it."""
        nonlocal stopped
        if stopped:
            return
        stopped = True
        deadline = None
        if stop_requested_at is not None:
            deadline = stop_requested_at + STOP_DEADLINE
        remaining = dispatch.stop_all(deadline=deadline)
        if remaining:
            warn(f"tiles still running after shutdown: {', '.join(remaining)}")

    def on_sigint(signum, frame):
        # Only raise the flag (§12a). Doing the shutdown here would run while a
        # launch is still in flight - its player is not tracked yet - and a second
        # Ctrl+C could interrupt a cleanup that had already started. `run` finishes
        # registering the in-flight tile, then shuts down through `finally`.
        request_stop()

    def register_tile(tile_id, item, renderer, proc, rect=None):
        # The registry is the authority on the instance: attach the child here
        # (SPAWNING -> RUNNING), then the IPC client once it exists. Tracking the
        # child before the client is created means a control-pipe failure can
        # still leave shutdown able to terminate the process.
        registry.attach_process(tile_id, proc)
        instance = dispatch.add_instance(tile_id, proc, renderer.terminate, tile_label(item),
                                         cleanup=getattr(renderer, "cleanup", None),
                                         seekable=getattr(renderer, "seekable", False),
                                         rect=rect)
        instance.ipc = tile_ipc(renderer, tile_id)
        registry.attach_ipc(tile_id, instance.ipc)

    # §12d: SPACE reshuffles the tileset. The handler runs on the hook's pump thread,
    # where doing the relayout itself would block the message pump (and a low-level
    # hook that does not return promptly is dropped by Windows), so it only raises a
    # request flag. `relayout_active` disables the handler while the main loop is
    # mid-relayout, so further presses cannot start a concurrent relayout.
    relayout_request = threading.Event()
    relayout_active = False

    def on_relayout_key(event, d):
        if relayout_active:
            return
        relayout_request.set()

    # §12e: LEFT/RIGHT step the video tiles' play position. Like the relayout
    # key, the handler only queues on the pump thread - the IPC sends run on the
    # main thread, so a tile whose pipe is slow cannot stall the hook, and
    # presses that land between polls accumulate instead of being dropped.
    pending_seeks = deque()
    # §12e: the current seek interval (index into SEEK_INTERVALS, default 1 %).
    # UP/DOWN move it along the ladder; LEFT/RIGHT step by the interval in
    # force at the press. Both kinds of handler only queue on the pump thread,
    # so the IPC sends and the interval announcement run on the main thread.
    seek_interval_index = 0
    pending_intervals = deque()

    def make_seek_handler(direction):
        def on_seek_key(event, d):
            pending_seeks.append(direction * SEEK_INTERVALS[seek_interval_index])
        return on_seek_key

    def make_interval_handler(delta):
        def on_interval_key(event, d):
            pending_intervals.append(delta)
        return on_interval_key

    def do_relayout():
        """Replace the running tiles with a freshly sampled, distinct layout (§12d).

        Up to RELAYOUT_ATTEMPTS fresh weighted samples are packed; the first whose
        layout differs from the one on screen wins. The new tiles are launched while
        the old ones are still up, parked at the bottom of the z-order, raised
        together once every new window exists, and only then are the old tiles
        stopped - so the desktop never shows through. If no distinct layout turns up,
        or a launch or window never arrives, the current tiles are kept untouched.
        A stop request (ESC/Q/Ctrl+C) at any stage ends the relayout: the
        window wait and the raise check poll the flag, and a stop request
        before the old batch is retired skips the retirement - both batches
        stay registered and the normal shutdown stops them concurrently under
        one deadline (§12d).
        """
        nonlocal tiles, unused
        if not tiles:
            return
        current_sig = layout_signature([(t["rect"], t["item"]) for t in tiles])
        n = len(tiles)
        found = None
        for variant in range(RELAYOUT_ATTEMPTS):
            if stop_requested:
                return
            sample = select(pool, n)
            # pack pairs rect k with item k, so the item order is fixed first (§10.5).
            sample.sort(key=lambda item: (item.width / item.height, item.path), reverse=True)
            try:
                # `variant` walks pack's ranked partitions: with a pool
                # smaller than tile-min the repeats give the same ratios
                # every time, so only a different partition makes the
                # layout distinct (the initial launch uses variant 0).
                raw = layout.plan(W, H, sample, cfg, variant=variant)
            except Exception:
                continue  # this sample does not pack; try another
            candidate = rects_valid(raw, W, H, n)
            if candidate is None:
                continue
            strict_aspect_pass(candidate, sample, pool)
            abs_rects = [Rect(r.x + ox, r.y + oy, r.w, r.h) for r in candidate]
            if layout_signature(list(zip(abs_rects, sample))) != current_sig:
                found = (candidate, sample)
                break
        if found is None:
            warn(f"relayout: no distinct layout in {RELAYOUT_ATTEMPTS} attempts — "
                 f"keeping the current tiles")
            return
        candidate, sample = found
        abs_rects = [Rect(r.x + ox, r.y + oy, r.w, r.h) for r in candidate]
        pairs = sorted(zip(abs_rects, sample), key=lambda p: (p[0].y, p[0].x))

        def discard(launched):
            """Tear down just-launched tiles after a failed relayout (§12d).

            The same cancellation-aware concurrent group stop the retirement
            uses, not a serial terminate per tile: one stuck player must not
            stack its waits in front of the others, and a stop request that
            lands mid-rollback ends the group within one join slice instead
            of holding the active tiles back. Every tile not confirmed gone
            stays registered - failed ids keep their instance and registry
            entry - and the normal shutdown stops them under the deadline
            measured from the press.
            """
            ids = [t["id"] for t in launched]
            for tile_id in ids:
                registry.mark_stopping(tile_id)
            failed = set(dispatch.stop_group(ids, cancel=lambda: stop_requested))
            for t in launched:
                if t["id"] in failed:
                    warn(f"relayout: could not stop tile {t['id']} — keeping it tracked for shutdown")
                    continue
                inst = dispatch.instances.get(t["id"])
                if inst is not None and inst.ipc is not None:
                    try:
                        inst.ipc.close()
                    except Exception:
                        pass
                dispatch.remove_instance(t["id"])
                registry.retire(t["id"])

        new_tiles = []
        for num, (rect, item) in enumerate(pairs, 1):
            if stop_requested:
                # A stop request ends the relayout here: every launched tile
                # stays registered, and the normal shutdown stops both
                # batches concurrently under one deadline (§12d).
                return
            renderer = tile_renderer(cfg, item, renderers)
            tile_id = registry.register()
            proc = None
            try:
                # §12d: staged off-screen; the reveal move below puts the
                # window on `rect` once every replacement window is up.
                proc = renderer.launch(item, rect, cfg, tile_id, staged=True)
                register_tile(tile_id, item, renderer, proc, rect)
            except OSError as e:
                if proc is not None:
                    renderer.terminate(proc)
                registry.retire(tile_id)
                discard(new_tiles)
                warn(f"relayout: could not launch a new tile ({e}) — keeping the current tiles")
                return
            except BaseException:
                if proc is not None:
                    renderer.terminate(proc)
                registry.retire(tile_id)
                discard(new_tiles)
                raise
            new_tiles.append({"id": tile_id, "rect": rect, "item": item,
                              "proc": proc, "renderer": renderer})
            if verbose:
                print(f"relayout launch tile {num}: {tile_label(item)}")

        # Park every new window at the bottom of the z-order until all are up, so the
        # old layout stays on screen; then raise them together as one swap.
        for t in new_tiles:
            hwnd = wait_for_window(t["proc"].pid, WINDOW_TIMEOUT,
                                   cancel=lambda: stop_requested)
            if hwnd is None:
                if stop_requested:
                    return  # Both batches go to the normal shutdown (see above).
                discard(new_tiles)
                warn("relayout: a new tile never opened a window — keeping the current tiles")
                return
            registry.set_hwnd(t["id"], hwnd)
            t["hwnd"] = hwnd
            if not set_window_zorder(hwnd, to_front=False):
                if stop_requested:
                    return
                discard(new_tiles)
                warn("relayout: could not park a new window — keeping the current tiles")
                return
        # Reveal: every replacement window is up and parked beneath the old
        # layout, so one move pass puts them on their rects - still parked
        # (SWP_NOZORDER) and unfocused - and only then does the raise commit
        # the swap. A window that cannot be moved is a failed replacement:
        # the swap is discarded like a missing window, and its window stays
        # off-screen until the process is torn down.
        for t in new_tiles:
            if not _move_window(t["hwnd"], t["rect"]):
                discard(new_tiles)
                warn("relayout: could not move a new window into place — keeping the current tiles")
                return
        if not _raise_new_tiles(new_tiles, registry, cancel=lambda: stop_requested):
            if stop_requested:
                return  # Both batches go to the normal shutdown (see above).
            discard(new_tiles)
            warn("relayout: could not raise every new window — keeping the current tiles")
            return
        # The raise verified the new tiles above every window on screen, but
        # closing an old tile promotes the next window in the z-order to
        # foreground, and activation raises it to the top of the normal
        # band: if the console is next in line, it ends up covering the
        # new tiles. Sink it now, and again once the old tiles are gone.
        _sink_console()

        # Retire the old tiles from behind the now-raised new layout. A stop
        # request here skips the retirement entirely: the old tiles stay
        # tracked in dispatch and the registry, and the normal shutdown stops
        # both batches concurrently under one deadline (§12d).
        if stop_requested:
            return
        for t in tiles:
            registry.mark_stopping(t["id"])
        # One concurrent stop attempt set under one shared deadline - the
        # machinery stop_all uses, for just this batch - so a tile whose pipe
        # cannot be opened cannot stall the retirement behind serial retries.
        # A stop request that lands mid-retirement ends the joins within one
        # slice: every tile not confirmed gone stays tracked, and the shutdown
        # that follows the press retries it under the deadline measured from
        # the press, while the replacements keep their own tiles registered.
        failed = dispatch.stop_group([t["id"] for t in tiles],
                                     cancel=lambda: stop_requested)
        for t in tiles:
            if t["id"] in failed:
                continue  # Keep the surviving instance tracked for final shutdown.
            inst = dispatch.instances.get(t["id"])
            if inst is not None and inst.ipc is not None:
                try:
                    inst.ipc.close()
                except Exception:
                    pass
            dispatch.remove_instance(t["id"])
            registry.retire(t["id"])
        # Every old window that closed could have promoted the console
        # above the new tiles; with them gone nothing can promote it
        # again, so sink it once more and it stays behind (§12d).
        _sink_console()
        tiles = new_tiles
        used = {t["item"].path for t in tiles}
        unused = [item for item in pool if item.path not in used]
        print(f"tyler: relaid out into {len(tiles)} tiles")

    for key in (VK_ESCAPE, VK_Q):
        dispatch.bind(key, on_stop_key)
    dispatch.bind(VK_SPACE, on_relayout_key)
    dispatch.bind(VK_LEFT, make_seek_handler(-1))
    dispatch.bind(VK_RIGHT, make_seek_handler(1))
    dispatch.bind(VK_UP, make_interval_handler(1))
    dispatch.bind(VK_DOWN, make_interval_handler(-1))
    previous_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, on_sigint)

    tiles = []
    try:
        if not hook.install():
            warn("keyboard hook could not be installed; ESC and Q will not close tiles, use Ctrl+C")

        for num, (rect, item) in enumerate(
            sorted(zip(rects, selected), key=lambda t: (t[0].y, t[0].x)), 1
        ):
            if stop_requested:
                return EXIT_OK
            renderer = tile_renderer(cfg, item, renderers)
            tile_id = registry.register()
            proc = None
            try:
                proc = renderer.launch(item, rect, cfg, tile_id)
                register_tile(tile_id, item, renderer, proc, rect)
                tiles.append({"id": tile_id, "rect": rect, "item": item,
                             "proc": proc, "renderer": renderer})
            except OSError as e:
                if proc is not None:
                    renderer.terminate(proc)
                registry.retire(tile_id)
                fail(EXIT_BINARY, f"could not start renderer {renderer.__class__.__name__}: {e}")
            except BaseException:
                if proc is not None:
                    renderer.terminate(proc)
                registry.retire(tile_id)
                raise
            if verbose:
                print(f"launch tile {num}: {tile_label(item)}")

        used = {t["item"].path for t in tiles}
        unused = [item for item in pool if item.path not in used]
        order = {item.path: i for i, item in enumerate(pool)}
        failures = 0

        print(f"tyler: {len(tiles)} tiles running, SPACE to reshuffle, "
              f"LEFT/RIGHT to seek the video tiles ({SEEK_INTERVALS[0]:g}% steps), "
              f"UP/DOWN to change the seek interval, "
              f"ESC, Q or Ctrl+C to stop")
        while not stop_requested:
            while pending_intervals:
                # §12e: UP/DOWN move the seek interval along SEEK_INTERVALS
                # (1, 2, 4, 8, 16, 32 %); announce the new interval on the
                # primary (topmost, leftmost) tile, centred.
                seek_interval_index = seek_interval_after(
                    seek_interval_index, pending_intervals.popleft())
                messenger.push(f"Seek interval: {SEEK_INTERVALS[seek_interval_index]:g}%",
                               duration=1.5)
            while pending_seeks:
                dispatch.seek(pending_seeks.popleft())
                # §12e: the step has landed, so show each seekable tile's new
                # position on itself, centred (§12f).
                messenger.show_timestamps()
            if relayout_request.is_set() and not relayout_active:
                relayout_request.clear()
                # §12f: announce the relayout on the primary (topmost,
                # leftmost) tile, top-left aligned, before the new tiles
                # are sampled. `pool` is the candidate set; the tile count
                # is drawn in [tile_min, tile_max] (§10.3).
                messenger.push(
                    f"creating new tileset from {len(pool)} with "
                    f"{cfg.layout.tile_min} - {cfg.layout.tile_max} tiles.",
                    alignment="top-left", duration=3.0)
                relayout_active = True
                try:
                    do_relayout()
                finally:
                    relayout_active = False
            if stop_requested:
                break
            for tile in tiles:
                if stop_requested:
                    break
                if tile["proc"].poll() is not None:
                    if stop_requested:
                        break
                    failures += 1
                    dead = tile["item"]
                    print(f"tile with origin at {tile['rect'].x}:{tile['rect'].y} died "
                          f"({dead.path}) — replacing, failures: {failures}", file=sys.stderr)
                    if stop_requested:
                        break
                    if failures >= MAX_FAILURES:
                        shutdown()
                        fail(EXIT_RUNTIME, f"{MAX_FAILURES} renderer failures, giving up")
                    if stop_requested:
                        break
                    if not unused:
                        # §10.4: a repeated tileset has every pool item on
                        # screen, so the replacement is drawn from the whole
                        # pool again - the dead tile's own media may return.
                        unused = list(pool)
                    replacement = max(unused, key=lambda i: (i.weight, -order[i.path]))
                    unused.remove(replacement)
                    cleanup = getattr(tile["renderer"], "cleanup", None)
                    if cleanup is not None:
                        cleanup(tile["proc"])
                    if stop_requested:
                        break
                    # The dead instance leaves both authorities: the registry
                    # retires it and the dispatch layer forgets it (its pid may
                    # be reused, and its pipe is gone with the player). The
                    # replacement is a fresh tile under a freshly drawn id.
                    registry.retire(tile["id"])
                    dead = dispatch.instances.get(tile["id"])
                    if dead is not None and dead.ipc is not None:
                        try:
                            dead.ipc.close()
                        except Exception:
                            pass
                    dispatch.remove_instance(tile["id"])
                    tile["id"] = registry.register()
                    tile["item"] = replacement
                    proc = None
                    try:
                        tile["renderer"] = tile_renderer(cfg, replacement, renderers)
                        proc = tile["renderer"].launch(replacement, tile["rect"], cfg,
                                                       tile["id"])
                        register_tile(tile["id"], replacement, tile["renderer"], proc,
                                      tile["rect"])
                        tile["proc"] = proc
                    except OSError as e:
                        if proc is not None:
                            tile["renderer"].terminate(proc)
                        shutdown()
                        fail(EXIT_BINARY, f"could not relaunch renderer: {e}")
                    except BaseException:
                        if proc is not None:
                            tile["renderer"].terminate(proc)
                        raise
            time.sleep(POLL_SECONDS)
    finally:
        # Cleanup errors (a raising close_ipc, say) still surface, but they must
        # not strand the caller with the flag-only handler above.
        try:
            hook.uninstall()
            shutdown()
            dispatch.close_ipc()
        finally:
            # An in-process caller keeps its own Ctrl+C behaviour after the run ends.
            signal.signal(signal.SIGINT, previous_sigint)
    return EXIT_OK
