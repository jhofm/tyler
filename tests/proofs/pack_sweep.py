"""Validate layouts/pack.py against the §15 acceptance numbers.

Run from the repo root:  python tests/proofs/pack_sweep.py
"""

import random
import time
from math import gcd
from types import SimpleNamespace
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))           # tests/proofs
ROOT = os.path.dirname(os.path.dirname(HERE))               # repo root
sys.path.insert(0, ROOT)

import src.layouts.pack as pk
from src.layouts.pack import Layout

from src.config import LayoutConfig
from src.media import MediaItem
from src.mode_run import strict_aspect_pass, validate_rects

SCREENS = [(1920, 1080), (2560, 1440), (3840, 2160), (1920, 1200),
           (1366, 768), (3440, 1440), (1280, 720), (1080, 1920),
           (800, 600), (3840, 1080), (1440, 900), (2560, 1080),
           (2160, 3840), (1600, 1200), (3840, 2400)]
POOLS = {
    "16:9 only": [(16, 9)] * 15,
    "mixed": [(16, 9)] * 10 + [(4, 3)] * 6 + [(1, 1)] * 3,
    "wide": [(16, 9)] * 8 + [(21, 9)] * 2 + [(4, 3)] * 5 + [(1, 1)] * 4 + [(9, 16)] * 2,
    "portrait": [(9, 16)] * 6 + [(3, 4)] * 5 + [(1, 1)] * 4,
}
# pack only reads cfg.layout, so a stand-in is enough for the harness
cfg = SimpleNamespace(layout=LayoutConfig("pack", 60, 6, 15))
lay = Layout()


def stats(W, H, ratios, n):
    items = [MediaItem(f"M{i}.mp4", a, b, "", 0.5, None) for i, (a, b) in enumerate(ratios)]
    items.sort(key=lambda i: (i.width / i.height, i.path), reverse=True)
    t = time.time()
    rects = validate_rects(lay.plan(W, H, items, cfg), W, H, n)
    strict_aspect_pass(rects, items, items)
    el = time.time() - t
    area = sum(r.w * r.h for r in rects)
    dev = max(abs(r.w / r.h - i.width / i.height) / (i.width / i.height) for r, i in zip(rects, items))
    exact = sum(1 for r, i in zip(rects, items) if r.w * i.height == r.h * i.width)
    return area / (W * H), min(min(r.w, r.h) for r in rects), dev, exact, el, len(rects)


runs = 0
cov = 0.0
fails = 0
first_fail = ""
tiny = 0
dev_ok = 0
exact_runs = 0
worst_dev = 0.0
worst_cov = (1.0, None)
slowest = (0.0, None)
for W, H in SCREENS:
    for name, pool in POOLS.items():
        for n in range(6, 16):
            try:
                c, ms, d, ex, el, count = stats(W, H, pool[:n], n)
            except (SystemExit, ValueError) as e:
                fails += 1
                first_fail = first_fail or str(e)
                continue
            runs += 1
            cov += c
            worst_dev = max(worst_dev, d)
            worst_cov = min(worst_cov, (c, (W, H, name, n)))
            slowest = max(slowest, (el, (W, H, name, n)))
            if d <= 0.02:
                dev_ok += 1
            if ex == n:
                exact_runs += 1
            if ms < 60:
                tiny += 1
print(f"runs {runs} mean coverage {cov / runs * 100:.1f}% runs with no valid packing {fails}"
      + (f" (first: {first_fail})" if fails else ""))
print(f"within 2%: {dev_ok}/{runs}  fully exact: {exact_runs}/{runs}  tiles <60px: {tiny}")
print(f"worst dev {worst_dev * 100:.2f}%  worst coverage {worst_cov[0] * 100:.1f}% at {worst_cov[1]}")
print(f"slowest {slowest[0]:.3f}s at {slowest[1]}")

random.seed(11)
RATIOS = [(16, 9), (4, 3), (1, 1), (21, 9), (9, 16), (3, 2), (16, 10), (5, 4),
          (64, 27), (2, 1), (1, 2), (3, 4)]

def items_of(ratios):
    it = [MediaItem(f"M{i}.mp4", a, b, "", 0.5, None) for i, (a, b) in enumerate(ratios)]
    it.sort(key=lambda i: (i.width / i.height, i.path), reverse=True)
    return it


# beam DP vs exact enumeration at the crossover: same n, both paths, area compared
gap = 0.0
tried = 0
limit = pk.EXACT_LIMIT
for _ in range(40):
    W, H = random.choice(SCREENS)
    pool = [random.choice(RATIOS) for _ in range(limit)]
    try:
        pk.EXACT_LIMIT = 0
        beam = sum(r[2] * r[3] for r in lay.plan(W, H, items_of(pool), cfg))
        pk.EXACT_LIMIT = limit
        exact = sum(r[2] * r[3] for r in lay.plan(W, H, items_of(pool), cfg))
    except ValueError:
        continue
    finally:
        pk.EXACT_LIMIT = limit
    tried += 1
    gap = max(gap, (exact - beam) / (W * H))
print(f"beam vs exact at n={limit}: {tried} pools, worst area loss {gap * 100:.3f}% of screen")

s_runs = s_cov = s_fails = s_dev_ok = s_exact = 0
s_worst_dev = 0.0
s_worst_cov = (1.0, None)
stress_fail = ""
t0 = time.time()
for _ in range(1500):
    W, H = random.choice(SCREENS)
    n = random.randint(6, 15)
    pool = [random.choice(RATIOS) for _ in range(n)]
    try:
        c, ms, d, ex, el, count = stats(W, H, pool, n)
    except (SystemExit, ValueError) as e:
        s_fails += 1
        stress_fail = stress_fail or str(e)
        continue
    s_runs += 1
    s_cov += c
    s_worst_dev = max(s_worst_dev, d)
    s_worst_cov = min(s_worst_cov, (c, (W, H, n, pool)))
    if d <= 0.02:
        s_dev_ok += 1
    if ex == n:
        s_exact += 1
print(f"stress runs {s_runs + s_fails} mean coverage {s_cov / s_runs * 100:.1f}% "
      f"no valid packing {s_fails}")
print(f"stress within 2% {s_dev_ok}/{s_runs} fully exact {s_exact}/{s_runs} worst dev {s_worst_dev * 100:.2f}%")
print(f"stress worst coverage {s_worst_cov[0] * 100:.1f}% at {s_worst_cov[1]}")
if stress_fail:
    print(f"stress first failure: {stress_fail}")

# edge cases the spec names
for W, H, n in [(100, 100, 6), (2, 2, 3), (1920, 1080, 40), (640, 360, 20), (1920, 1080, 1)]:
    pool = [(16, 9)] * n
    try:
        c, ms, d, ex, el, count = stats(W, H, pool, n)
        print(f"edge {W}x{H} n={n}: coverage {c * 100:.1f}% min side {ms} dev {d * 100:.2f}% rects {count}")
    except (SystemExit, ValueError) as e:
        print(f"edge {W}x{H} n={n}: exit 3 ({e})")

# how large n can get before the 136 px column floor makes packing impossible
for W, H in [(1920, 1080), (2560, 1440), (3440, 1392), (1366, 768), (1280, 720)]:
    row = []
    for n in (15, 30, 40, 60):
        ok = 0
        for _ in range(20):
            pool = [random.choice(RATIOS) for _ in range(n)]
            try:
                stats(W, H, pool, n)
                ok += 1
            except (SystemExit, ValueError):
                pass
        row.append(f"n={n}: {ok}/20")
    print(f"feasibility {W}x{H}  " + "  ".join(row))
print(f"total {time.time() - t0:.1f}s")
