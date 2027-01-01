## 10. Run mode

### 10.1 Screen region — work area of the primary monitor

```python
from ctypes import wintypes

user32 = ctypes.windll.user32

class RECT(ctypes.Structure): _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                                         ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
class MONITORINFO(ctypes.Structure): _fields_ = [("cbSize", ctypes.c_int),
                                                 ("rcMonitor", RECT), ("rcWork", RECT),
                                                 ("dwFlags", ctypes.c_int)]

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

mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(MONITORINFO)
h = user32.MonitorFromPoint(wintypes.POINT(0, 0), 1)  # 1 = MONITOR_DEFAULTTOPRIMARY
if h and user32.GetMonitorInfoW(ctypes.c_void_p(h), ctypes.byref(mi)):
    W, H = mi.rcWork.right - mi.rcWork.left, mi.rcWork.bottom - mi.rcWork.top
    if W >= 2 and H >= 2:
        return W, H, mi.rcWork.left, mi.rcWork.top     # size *and* origin
# some display drivers hand back an empty rectangle: fall back to screen size
# minus the taskbar window (Shell_TrayWnd), located with GetWindowRect
W, H = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)   # SM_CXSCREEN, SM_CYSCREEN
if W < 2 or H < 2:
    raise SystemExit(3)
taskbar = user32.FindWindowW("Shell_TrayWnd", None)
if taskbar:
    bar = RECT()
    if user32.GetWindowRect(ctypes.c_void_p(taskbar), ctypes.byref(bar)):
        ... subtract bar.left/right/top/bottom ...
```

- The **taskbar is excluded** (that is what `rcWork` means; the fallback subtracts the `Shell_TrayWnd` window's rectangle from the screen rectangle). The fallback is a warning line on stderr, not a silent substitution.
- `work_area()` returns four values: width, height, and the work area's **origin** in absolute screen pixels. `pack` is called with `(W, H)` and emits rects in work-area space starting at `(0, 0)`; the core then adds the origin to every rect before validating the launch geometry, because `--geometry` is absolute. On the development machine the origin is `(0, 0)` (measured), so the addition is a no-op there — but a taskbar docked left or top makes it nonzero, and skipping it would place tiles under the taskbar.
- `ctypes.byref(mi)` is not optional: with no `argtypes`, ctypes copies the struct into the call and the filled rectangle is lost — the call returns true with `rcWork` all zero, which reads as a 0x0 work area. Set `argtypes`/`restype` as shown. Measured on the development machine: `rcWork` 3440×1392 out of a 3440×1440 screen (48 px taskbar), and the fallback path never triggers.
- `FindWindowW` also needs an explicit signature: it takes a window class and a window name, and returns a pointer-sized `HWND`. The taskbar lookup passes `("Shell_TrayWnd", None)` and declares `restype = ctypes.c_void_p`, so a 64-bit handle is not truncated to `c_int` before `GetWindowRect`.
- Coordinates passed to `--geometry` are **absolute screen pixels**, origin at the top-left of the screen. Layout coordinates are relative to the work area and are converted by adding the work-area origin (§10.1 bullet above).
- `W < 2 or H < 2` → exit 3.
- V1 targets the primary monitor only; `--screen` is never passed. Multi-monitor support is V2+.

### 10.2 Pool

Read the cache file for each resolved top directory:

- missing cache file → warning, skip that directory.
- missing `# root=` header, or a recorded root that does not match the resolved top directory → exit 3; do not use that cache.
- drop lines whose dimensions cannot be parsed, and lines with a malformed relpath (§8).
- when the entry that named the top was a *file* (not a directory), only that file enters the pool — a run started from one or more media files tiles only those files, never the rest of their folder (§4a, §16f); a directory entry tiles the whole folder.
- deduplicate by **absolute path under the OS's own case rule** (`root + relpath`, compared with `os.path.normcase`: case-insensitive on Windows, but `Straße` and `Strasse` stay distinct); first config entry wins, later duplicates warned and dropped.
- if every directory was skipped or empty → exit 3 (the pool is empty, so nothing can be tiled).

Each pool entry is a `MediaItem`.

**Tiles, not files.** Before the tile count is drawn, every renderer groups the files it
claims (§13.2) — `mpv-slideshow` merges same-ratio images into one tile with the rest of
the group as its playlist, `mpv-video` groups nothing. The pool the rest of §10 works on
is that list of tiles: `len(pool)` counts tiles, `item.slides` is the playlist beyond the
first file, `item.weight` is the group's total weight, and `item.width`/`item.height` are
the largest slide so the rect fits every one of them.

### 10.3 Tile count

```
n = random.randint(tile_min, tile_max)
if n < 1: exit 3
```

`n` is drawn **once per run**, freshly every run (no persistence). `n` is
**not clamped to the pool**: a tileset smaller than `tile-min` keeps the drawn
count, and the missing tiles are filled with repeats (§10.4) — `run` on one
video with `--tile-min 9` spawns nine tiles playing that video.

### 10.4 Selection — weighted sampling, repeats only when the pool runs dry

Sequential, in pool order, no sorting:

```
remaining = list(pool)
for _ in range(n):
    if not remaining:
        remaining = list(pool)   # pool exhausted: a fresh pass, repeats allowed
    total = sum(item.weight for item in remaining)
    if total <= 0:
        pick = random.choice(remaining)
    else:
        r = random.uniform(0, total)
        for item in remaining:
            r -= item.weight
            if r <= 0:
                pick = item
                break
        else:
            pick = remaining[-1]          # guard against floating-point drift
    selected.append(pick)
    remaining.remove(pick)
```

While unused items remain, every pick is distinct: with `n <= len(pool)` no
file reaches two tiles. When the pool runs dry (`n > len(pool)`, the tileset
is smaller than the tile count) the next pick starts a fresh weighted pass
over the whole pool and items repeat. Every pass is a weighted draw without
replacement over the full pool, so whole passes give each file the same tile
count and only the draws past the last whole pass can separate files by
weight — heavier media are likelier to be the ones that play one tile more.

### 10.5 Layout — aspect-first column packing (`pack`)

Core types (used across modes, defined once in `src/media.py`):

```python
@dataclass
class Rect:
    x: int; y: int; w: int; h: int

@dataclass
class MediaItem:
    path: str; width: int; height: int; ratio: str; weight: float; duration: float | None
```

`reduced(W, H)` returns `(W//g, H//g)` with `g = gcd(W, H)`.

Layout is a **plugin**, discovered exactly like a renderer (§13): `layout.type: pack` → `src/layouts/pack.py`, class `Layout`. Its options are `layout.min-cell`, `layout.tile-min` and `layout.tile-max`. V1 ships one plugin; `tests/proofs/pack_sweep.py` measures `src/layouts/pack.py` directly,
and the numbers in §15 are its output.

```python
# src/layouts/pack.py
class Layout:
    name: str
    def plan(self, W: int, H: int, items: list[MediaItem], cfg: Config) -> list[Rect]: ...
```

Contract every layout plugin must satisfy — core asserts it before launching anything:

1. exactly `len(items)` rects, one per tile;
2. integer `x, y, w, h`, `w >= 1`, `h >= 1` — core accepts a `Rect` or a 4-element list/tuple for each rect; anything else is a malformed rect (exit 3);
3. every rect inside the work area; interiors pairwise disjoint;
4. coverage is **not** required to be 100 %: uncovered pixels are the desktop showing through;
5. each rect is sized for the aspect ratio of the item placed in it;
6. `rects[k]` belongs to `items[k]` — core sorts `items` once before calling `plan` (descending float `width/height`, ties by path) and keeps that order for the strict aspect pass in §10.6;
7. on a work area big enough to host it, no rect is narrower than **136 px** or shorter than **39 px**. Those are the measured Windows window minimums (§14 risk 2): a rect below them gets a window physically larger than the rect, so the "pairwise disjoint" guarantee is false in pixels even though the rects are disjoint in math.

Violating 1–3 or 7 is **exit 3** (degenerate layout), not a crash. `n > W * H` → exit 3 before the plugin is even called.

**Family.** `pack` packs *columns*. A row layout is the same algorithm on the transposed screen (`W ↔ H`, every ratio inverted, rects mapped back), so both families are scored and the better one wins. Columns run left to right from the work area's left edge; unused width is a strip on the right (a strip at the bottom for the row family).

**Columns.** Because core already sorted the items by descending ratio, a contiguous run of the list is a set of similar ratios that can share a column. Each contiguous group `items[i:j]` with reduced ratios `a_k : b_k` becomes one column:

- `L = lcm(a_k)`, `P = sum(b_k * L // a_k)` — one common multiple for the whole group, not a running one, so `P / L` is exactly `sum(b_k / a_k)`. The column width is `w = min(H * L // P, avail)`: the widest width whose exact stack still fits `H` in the space left, in integers only. There is no float `D = sum(b_k / a_k)` step — `floor(H / D)` can land a pixel above what the ratios actually permit, and then the "exact" width has to be searched for separately.
- **Exact pass:** the column is accepted with deviation 0 when `w % L == 0`: for reduced ratios `a_k | w` for every k is the same condition as `L | w`, which is what makes each `h_k = w * b_k / a_k` an integer. A width that is not a multiple of `L` rounds heights down, so it falls through to the rounding pass at that same width.
- Otherwise `h_k = max(h_floor, round(w * b_k / a_k))`; if the stack overshoots `H`, the excess is given back round-robin over the tiles above the floor, with a fast reject when the shaveable room is smaller than the excess — no distribution fits. A column that comes up short leaves a gap at its bottom — that is the accepted V1 trade-off.
- A group is rejected if the available width is below the effective width floor, or any height ends up below the effective height floor, or the stack still overshoots `H`; the column's own width is never rejected for being below the width floor — it is widened to it. The floors are `max(layout.min-cell, 136)` and `max(layout.min-cell, 39)` on a work area large enough for them; on a work area smaller than the OS minimum the floors collapse to `layout.min-cell` alone.

This is `src/layouts/pack.py::_column` with the docstring and a couple of comments elided; the statements are identical:

```python
@lru_cache(maxsize=16384)         # same group, many widths: memoise the column
def _column(group, H, w_floor, h_floor, avail, orig=None, row=False):
    # group = ((a, b), ...), reduced ratios; orig = the same tiles' ratios in
    # original coordinates (the row family packs the transposed screen)
    if orig is None:
        orig = group
    if avail < w_floor:
        return None
    L = 1
    for a, _ in group:
        L = lcm(L, a)
    P = sum(b * (L // a) for a, b in group)   # height sum in units of w / L
    w = min((H * L) // P, avail)
    if w < w_floor:
        w = w_floor        # widen rather than reject; `_score` bounds the deviation

    if w % L == 0:
        hs = [w * b // a for a, b in group]
        if min(hs) >= h_floor and sum(hs) <= H:
            return (w, sum(hs), 0.0, min(w, min(hs)), hs)

    hs = []
    for a, b in group:
        hs.append(max(h_floor, round(w * b / a)))
    over = sum(hs) - H
    if over > 0:
        if sum(h - h_floor for h in hs) < over:
            return None    # fast reject: no distribution fits
        order = sorted(range(len(group)), key=lambda i: -hs[i])
        while over > 0:
            active = [idx for idx in order if hs[idx] > h_floor]
            full_passes = min(over // len(active), min(hs[idx] - h_floor for idx in active))
            if full_passes == 0:
                for idx in active[:over]:
                    hs[idx] -= 1
                break
            for idx in active:
                hs[idx] -= full_passes
            over -= full_passes * len(active)
    if min(hs) < h_floor or sum(hs) > H:
        return None
    if row:
        # score the displayed ratio against the item's own ratio in original
        # coordinates; the transposed ratio underestimates wide-tile deviation
        dev = max(abs(h / w - a / b) / (a / b) for (a, b), h in zip(orig, hs))
    else:
        dev = max(abs(w / h - a / b) / (a / b) for (a, b), h in zip(orig, hs))
    return (w, sum(hs), dev, min(w, min(hs)), hs)
```

**Partition.** Choose the cut positions that split the sorted list into contiguous groups. `n <= 16` → all `2**(n-1)` patterns; `n > 16` → beam DP of width 100 over prefix positions bucketed by used width. At `n = 16` the beam differs from exact enumeration by at most 15.684 % of screen area (40 random pools). The gap measures the exact path's improvement, not a beam regression: the aspect-aware reservation lets exact enumeration find row-family layouts the floor reservation missed, while the beam — which keeps the floor reservation — picks the same layouts as before on all 40 pools.

**Reservation.** A column takes at most the width left after every later column reserves the narrowest width at which it can still stay within `DEV_LIMIT` (`_reserve_width`: an ascending scan of the widths from the deviation bound up to `(H * L) // P`, memoised once per partition in a cache bounded like `_column`'s, so repeated SPACE relayouts cannot retain every group tuple ever seen). Reserving only the 136 px floor is too narrow for groups whose within-budget width sits far above the floor: on 460×77 with an 8:1 and a 4:1 item and a 39 px floor, the 8:1 column took its ideal 324 px and left the 4:1 column 136 px — a 12.82 % deviation — while reserving the 153 px that 4:1 needs lets the 8:1 column settle at 307 px and both tiles land inside the 2 % budget (`tests/unit/test_layouts.py::TestAspectAwareReservation`). The beam keeps the plain floor reservation: it has no lookahead for the final column count, and over-reserving can kill feasible `n > 16` layouts.

**Score**, lexicographic:

```
(1 if every tile is within DEV_LIMIT = 2 % of its own ratio else 0,
 covered area,
 -worst deviation,
 smallest tile side)
```

Aspect fidelity is primary: an all-exact packing that leaves 15 % of the screen empty beats a full-coverage packing with distorted tiles. `layout.min-cell` is relaxed 60 → 20 → 1 only when **no** packing fits the current floor — on any normal screen that ladder is a no-op, because the 136 px / 39 px window minimums already dominate the 60 px cell. It only bites on work areas too small to host the minimums.

A column whose exact-fit width is *below* the floor is widened to it and its heights shaved back inside the work area, then scored on the deviation that results: a 136×1090 item on a 1920×1080 area packs as 136×1080 (0.93 %), not as "infeasible" (`tests/unit/test_layouts.py`).

Measured by `tests/proofs/pack_sweep.py` (see §15): 600 runs across 15 screens, 4 pools and `n = 6..15`, all packable → mean coverage 98.0 % (worst 86.1 % on 1366×768 with a 16:9 pool at `n = 6`), 0 invalid geometries, 597/600 with every tile within 2 % of its ratio (126/600 pixel-exact); the other 3 pack over budget (worst 126.67 %) because the 136 px / 39 px window floors leave no within-budget packing for those pools — the search is exact at `n ≤ 16`, so that is provable — and the packer takes the best-coverage packing rather than exiting. No tile side under 60 px, slowest layout 0.315 s (1920×1200 mixed pool, `n = 15`).

### 10.6 Strict aspect pass

`pack` sizes every rect from the ratio of the item it is given, so most tiles are already pixel-exact. The pass repairs the rounding cases. A tile is **matched** iff, by integer cross-multiplication,

```
tile.w * item.height == tile.h * item.width
```

For each unmatched tile, in order sorted by `(y, x)`:

- search the **unused** pool — the pool minus the items currently placed in
  tiles — for an item satisfying the same equality against the tile's rect.
  A repeated tileset (§10.4) places one file in several rects; the file counts
  as used until **every** rect holding it is swapped away, so the pass never
  draws a file another tile still holds while an unused match exists;
- take the one with the highest `weight` (ties: first in pool order) and swap it into the tile; the displaced sampled item returns to the unused pool;
- if none exists, keep the sampled item.

The pass runs **once**, in that order; cascades are not re-processed. A swap changes only the file in a rect, never the rect, so the geometry invariants of §10.5 are untouched. Unmatched tiles are letterboxed by mpv: a tile whose ratio is off by δ leaves bands covering exactly δ of its area (≤ 2 % by §10.5) — V1 does **not** crop. `--panscan=1.0` is the crop-to-fill alternative and is deliberately unused; see §11 note.

---

[← Back to tyler-spec.md](../tyler-spec.md)
