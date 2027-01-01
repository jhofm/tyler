"""pack — V1 layout plugin: aspect-first column packing (docs/tyler-spec.md §10.5).

`plan` fills the work area with columns. A column is a stack of tiles sharing one
width, each height derived from its own aspect ratio. A column whose ideal width
exceeds the room left on the screen is capped to that room and leaves a gap at its
bottom; leftover space is a strip on the right. The mirrored row family (rows fill
the width, leftover strip at the bottom) is scored too and the better family wins.

Grouping runs over contiguous runs of the item list, which core has already sorted
by descending ratio, so similar ratios share a column. Partitions are enumerated
exactly for n <= EXACT_LIMIT (2**(n-1) cut patterns) and by beam DP above it. A
partition is scored by (every tile within DEV_LIMIT of its ratio, covered area,
-worst deviation, smallest tile side): aspect fidelity is bought with coverage,
never the reverse. When a column's exact-fit width is smaller than the usable
floor, it is widened to the floor and its heights shaved back inside the work
area, so a small letterbox is preferred over declaring the column impossible.
Each column reserves, for every column after it, the narrowest width at which
that column can stay within its ratio budget, so an early column cannot claim
room a later column needs (§10.5).

Guarantees: exactly len(items) rects, integer coordinates, pairwise disjoint, inside
the work area, and — whenever such a packing exists — every rect within DEV_LIMIT
(2 %) of its item's ratio. Every rect is also at least 136 px wide and 39 px tall
(the measured Windows window minimum) whenever the work area is big enough for it;
below that the OS silently enlarges the window and tiles would overlap. Returns
(x, y, w, h) tuples; core normalises them to Rect.
"""
from functools import lru_cache
from math import gcd, lcm

DEFAULT_MIN_CELL = 60   # hard floor for a usable tile; relaxed only if nothing fits
MIN_WINDOW_WIDTH = 136  # measured: Windows widens any window narrower than this
MIN_WINDOW_HEIGHT = 39  # measured: Windows raises any window shorter than this
BEAM = 100              # partition search width above EXACT_LIMIT
EXACT_LIMIT = 16
DEV_LIMIT = 0.02        # every tile must be within 2 % of its own ratio


def reduce(a, b):
    g = gcd(a, b)
    return (a // g, b // g)


@lru_cache(maxsize=16384)
def _column(group, H, w_floor, h_floor, avail, orig=None, row=False):
    """Best column for `group` (a tuple of reduced (a, b) ratios) inside `avail` px.

    Memoised on the group: the exact enumeration asks for the same contiguous group
    at many different widths, so the tuple has to stay hashable.

    w_floor / h_floor are the smallest usable width and height: the configured
    `layout.min-cell`, raised to the Windows window minimum. A rect below the OS
    minimum gets a window physically larger than the rect, which breaks the
    disjointness invariant.

    `orig` holds the reduced ratios in original coordinates, aligned with `group`
    (it defaults to `group`); the row family packs the transposed screen, so its
    `group` entries are the inverted `orig` entries, and `row` marks that packing.
    The returned deviation is measured per tile in original coordinates — the
    ratio the rect actually displays — for both families.

    Returns (width, used_height, worst_dev, min_side, [heights]) or None.
    """
    if orig is None:
        orig = group
    if avail < w_floor:
        return None
    # For reduced ratios, all tile heights are integral exactly when the
    # width is divisible by the least common multiple of the numerators.
    L = 1
    for a, _ in group:
        L = lcm(L, a)
    P = sum(b * (L // a) for a, b in group)
    w = min((H * L) // P, avail)
    if w < w_floor:
        # The width that fills the height exactly is below the usable floor: widen
        # the column to the floor and letterbox the tiles instead of declaring the
        # column infeasible. `_score` only lets this win while the deviation stays
        # inside DEV_LIMIT.
        w = w_floor

    if w % L == 0:
        hs = [w * b // a for a, b in group]
        # `sum(hs) <= H` matters only for a floor-widened column: at the exact-fit
        # width the heights add up to H by construction.
        if min(hs) >= h_floor and sum(hs) <= H:
            return (w, sum(hs), 0.0, min(w, min(hs)), hs)

    hs = []
    for a, b in group:
        hs.append(max(h_floor, round(w * b / a)))
    over = sum(hs) - H
    if over > 0:
        # The column is taller than the work area: give the whole excess back,
        # round-robin over the tallest tiles. One pixel per tile is not enough —
        # a floor-widened column whose excess exceeds the tile count can still
        # land inside the deviation budget (136x1090 -> 136x1080 is 0.93 %).
        # Fast-reject when the shaveable room above the floor is less than the
        # excess: no distribution fits.
        if sum(h - h_floor for h in hs) < over:
            return None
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
        # The row family packs the transposed screen: a column tile of (w, h)
        # there is a real tile of (h, w). Score the displayed ratio against the
        # item's own ratio in original coordinates; the transposed ratio
        # underestimates the deviation of a tile that is too wide by a factor
        # of (1 + dev) and lets off-spec row layouts win.
        dev = max(abs(h / w - a / b) / (a / b) for (a, b), h in zip(orig, hs))
    else:
        dev = max(abs(w / h - a / b) / (a / b) for (a, b), h in zip(orig, hs))
    return (w, sum(hs), dev, min(w, min(hs)), hs)


# Bounded like _column: repeated SPACE relayouts (§12d) draw fresh group
# combinations from the media pool, and an unbounded cache would retain
# every ratio tuple ever seen for the life of the run.
@lru_cache(maxsize=16384)
def _reserve_width(group, H, w_floor, h_floor, orig=None, row=False):
    """Narrowest width at which `group` can form a column within the budget.

    Column packing reserves this width for every column after the current one
    (§10.5). Reserving only the width floor is too narrow for groups whose
    exact-fit width sits far above the floor: on 460x77 with 8:1 and 4:1 items
    and a 39 px floor, the 8:1 column takes its ideal 324 px, the 4:1 column is
    left 136 px — a 12.82 % deviation — while reserving the 153 px that 4:1
    needs lets the 8:1 column settle at 307 px and both tiles land inside the
    2 % budget.

    The scan runs over the widths that could be within budget — from
    max(w_floor, the deviation bound's floor) up to (H * L) // P, in ascending
    order — and returns the first width at which `_column` stays within
    DEV_LIMIT; widths above the exact-fit width behave identically to it
    (`_column` caps there), so the range covers every distinct column
    behaviour. The bound: a column's heights never drop below h_floor, so at
    width w a tile of ratio a:b displays at most w / h_floor, which stays
    within DEV_LIMIT only from (1 - DEV_LIMIT) * (a / b) * h_floor up; the
    truncation starts the scan at most a pixel early. The first hit is at most
    any other within-budget width, which is what keeps a feasible partition
    feasible. Returns w_floor when no width in the range is within budget: a
    floor-limited group keeps the old floor reservation.
    """
    if orig is None:
        orig = group
    L = 1
    for a, _ in group:
        L = lcm(L, a)
    P = sum(b * (L // a) for a, b in group)
    start = w_floor
    for a, b in group:
        start = max(start, int((1 - DEV_LIMIT) * (a / b) * h_floor))
    for w in range(start, (H * L) // P + 1):
        col = _column(group, H, w_floor, h_floor, w, orig, row)
        if col is not None and col[2] <= DEV_LIMIT:
            return w
    return w_floor


def _segs(ratios, W, H, w_floor, h_floor, cols, cuts, orig, row, res):
    """Turn a cut pattern into capped columns; None if the pattern is unusable.

    Each column may take at most the width left after reserving, for every
    column after it, the narrowest within-budget width of that column
    (`res[(i, j)]`, precomputed once per partition by `_reserve_width`).
    Without the reservation a partition's first column can claim the whole
    work area and the pattern looks impossible even though narrower earlier
    columns fit (§10.5).
    """
    bounds = (0,) + tuple(cuts)
    # sres[k]: width to reserve for columns k+1..end — the narrowest
    # within-budget width of each group, summed over the suffix.
    sres = [0] * (len(cuts) + 1)
    for k in range(len(cuts) - 1, -1, -1):
        sres[k] = sres[k + 1] + res[(bounds[k], bounds[k + 1])]
    avail = W
    eff = []
    i = 0
    for k, j in enumerate(cuts):
        room = avail - sres[k + 1]
        if room < w_floor:
            return None
        w, used, dev, minside, hs = cols[(i, j)]
        if w > room:
            col = _column(ratios[i:j], H, w_floor, h_floor, room, orig[i:j], row)
            if col is None:
                return None
            w, used, dev, minside, hs = col
        avail -= w
        eff.append((i, j, (w, used, dev, minside, hs)))
        i = j
    return eff


def _score(eff):
    """Aspect first, then covered area, then deviation, then tile size."""
    dev = max(c[2][2] for c in eff)
    area = sum(c[2][0] * c[2][1] for c in eff)
    return (dev <= DEV_LIMIT, area, -dev, min(c[2][3] for c in eff))


def _enumerate_exact(ratios, W, H, w_floor, h_floor, cols, orig, row):
    n = len(ratios)
    # Reservations for every contiguous group, computed once per partition:
    # the per-pattern suffix sums in `_segs` only add these up.
    res = {(i, j): _reserve_width(ratios[i:j], H, w_floor, h_floor, orig[i:j], row)
           for i in range(n) for j in range(i + 1, n + 1)}
    candidates = []
    for mask in range(1 << (n - 1)):
        cuts = [j for j in range(1, n) if (mask >> (j - 1)) & 1] + [n]
        i = 0
        for j in cuts:
            if (i, j) not in cols:
                break
            i = j
        else:
            eff = _segs(ratios, W, H, w_floor, h_floor, cols, cuts, orig, row, res)
            if eff is None:
                continue
            candidates.append((_score(eff), eff))
    candidates.sort(key=lambda c: c[0], reverse=True)
    return candidates


def _enumerate_beam(ratios, W, H, w_floor, h_floor, cols, orig, row, beam=BEAM):
    """Beam DP over prefix positions: keeps the `beam` best partitions of each prefix.

    A state is (used_width, score, columns); one state per (position, used_width)
    survives, and a position is truncated to `beam` states by score the first time it
    is visited — by then every shorter prefix has already contributed. Exact below
    EXACT_LIMIT, a tight approximation above it, where 2**(n-1) partitions would be
    2**59 at n = 60.
    """
    n = len(ratios)
    states = {0: [(0, (True, 0, 0.0, 10 ** 9), ())]}
    for i in range(n):
        cur = states.pop(i, None)
        if not cur:
            continue
        cur.sort(key=lambda s: s[1], reverse=True)
        for used, _unused_score, eff in cur[:beam]:
            avail = W - used
            if avail < w_floor:
                continue
            for j in range(i + 1, n + 1):
                v = cols.get((i, j))
                if v is None:
                    break
                # Leave at least one floor's width for the items after this one
                # (§10.5). The exact enumeration reserves aspect-aware widths
                # (`_reserve_width`); the beam has no lookahead for how many
                # columns remain, and over-reserving could kill feasible
                # layouts above EXACT_LIMIT, so it keeps the cheap floor.
                room = avail - w_floor if j < n else avail
                if room < w_floor:
                    break
                w, used_h, cdev, ms, hs = v
                if w > room:
                    col = _column(ratios[i:j], H, w_floor, h_floor, room,
                                  orig[i:j], row)
                    if col is None:
                        continue
                    w, used_h, cdev, ms, hs = col
                nxt_eff = eff + ((i, j, (w, used_h, cdev, ms, hs)),)
                nxt = (used + w, _score(nxt_eff), nxt_eff)
                lst = states.setdefault(j, [])
                old = next((s for s in lst if s[0] == nxt[0]), None)
                if old is None:
                    lst.append(nxt)
                elif nxt[1] > old[1]:
                    lst[lst.index(old)] = nxt
    final = states.get(n)
    if not final:
        return []
    candidates = sorted(((s[1], s[2]) for s in final), key=lambda c: c[0], reverse=True)
    return candidates


def _columns(ratios, W, H, w_floor, h_floor, orig, row):
    """Every contiguous group that can form a usable column."""
    n = len(ratios)
    cols = {}
    for i in range(n):
        for j in range(i + 1, n + 1):
            v = _column(ratios[i:j], H, w_floor, h_floor, W, orig[i:j], row)
            if v is not None:
                cols[(i, j)] = v
    return cols


def _partition(ratios, W, H, w_floor, h_floor, orig=None, row=False):
    """All feasible partitions of `ratios`, best score first."""
    # _column is memoised on the group, so groups must be hashable slices.
    ratios = tuple(ratios)
    if orig is None:
        orig = ratios
    orig = tuple(orig)
    cols = _columns(ratios, W, H, w_floor, h_floor, orig, row)
    if not cols:
        return None
    fn = _enumerate_exact if len(ratios) <= EXACT_LIMIT else _enumerate_beam
    return fn(ratios, W, H, w_floor, h_floor, cols, orig, row)


def _pack(W, H, ratios, w_floor, h_floor, orig=None, row=False):
    """Column packing: every feasible partition, best score first."""
    found = _partition(ratios, W, H, w_floor, h_floor, orig, row)
    out = []
    for key, segs in found:
        rects = []
        x = 0
        for i, j, (w, used, _dev, _minside, hs) in segs:
            y = 0
            for k, h in enumerate(hs):
                rects.append((x, y, w, h, ratios[i + k]))
                y += h
            x += w
        out.append((key, rects))
    return out


def _layout(W, H, ratios, n, min_cell=DEFAULT_MIN_CELL, variant=0):
    """Exactly n rects. Returns (rects, family) or None.

    `ratios` arrives in the order core sorted the items (descending float ratio);
    the sort below is stable, so rect k still belongs to item k. The min_cell floor
    is relaxed 60 -> 20 -> 1 only when no packing fits it, and packing stops at the
    first level where every tile is within DEV_LIMIT of its own ratio.

    `variant` picks the variant-th best packing at that level (0 = the best,
    as the initial launch uses); a relayout walks variants until its layout
    differs from the one on screen, so even a pool smaller than tile-min
    (repeats, same ratios) can repack differently.
    """
    if n <= 0 or n > W * H:
        return None
    ratios = sorted(ratios, key=lambda r: r[0] / r[1], reverse=True)
    for mc in (min_cell, 20, 1):
        # The Windows window minimum is a hard floor on any screen big enough to
        # host it: a rect below it gets a window physically larger than the rect,
        # so tiles would overlap. Only screens too small to host it fall back to
        # the relaxed cell.
        wf = max(mc, MIN_WINDOW_WIDTH) if W >= MIN_WINDOW_WIDTH else mc
        hf = max(mc, MIN_WINDOW_HEIGHT) if H >= MIN_WINDOW_HEIGHT else mc
        candidates = []
        for family in ("col", "row"):
            packed = (_pack(W, H, ratios, wf, hf) if family == "col"
                      else _pack(H, W, [(b, a) for a, b in ratios], hf, wf,
                                 orig=ratios, row=True))
            for key, rects in packed:
                if family == "row":
                    rects = [(y, x, h, w, (b, a)) for x, y, w, h, (a, b) in rects]
                candidates.append((key, family, rects))
        if not candidates:
            continue
        candidates.sort(key=lambda c: c[0], reverse=True)
        if not candidates[0][0][0]:
            continue  # nothing within DEV_LIMIT at this floor; relax it
        if variant:
            # Skip near-ties: a partition whose rect sizes all match the
            # best within 2 px is the same layout, not a repack.
            best_sizes = sorted((r[2], r[3]) for r in candidates[0][2])
            candidates = [
                c for c in candidates
                if any(abs(s[0] - b[0]) > 2 or abs(s[1] - b[1]) > 2
                       for s, b in zip(sorted((r[2], r[3]) for r in c[2]),
                                       best_sizes))
            ] or candidates[:1]
        key, family, rects = candidates[min(variant, len(candidates) - 1)]
        return rects, family
    return None


class Layout:
    name = "pack"

    def plan(self, W, H, items, cfg, variant=0):
        min_cell = cfg.layout.min_cell
        ratios = [reduce(item.width, item.height) for item in items]
        result = _layout(W, H, ratios, len(items), min_cell, variant=variant)
        if result is None:
            wf = max(min_cell, MIN_WINDOW_WIDTH) if W >= MIN_WINDOW_WIDTH else min_cell
            hf = max(min_cell, MIN_WINDOW_HEIGHT) if H >= MIN_WINDOW_HEIGHT else min_cell
            raise ValueError(
                f"pack cannot fit {len(items)} tiles in {W}x{H}: every column needs "
                f"at least {wf} px of width and every tile at least {hf} px tall, and "
                f"no partition of these aspect ratios fits both. Lower tile-max, or "
                f"use media with closer aspect ratios."
            )
        return [(x, y, w, h) for x, y, w, h, _ratio in result[0]]
