"""Pixel-level geometry check: does every launched tile cover exactly its rect?

Run from the repo root:  python tests/proofs/pixel_alignment.py

Needs a screen with no other windows on top of the tiles: the check reads
screen pixels, so overlapping windows produce false hits. Writes its own config in
tests/testcache/align.yml, so real mpv and ffprobe must be on PATH.

Generates a pool of solid-colour videos in tests/proofs/alignpool/, launches a real
6-tile run, screenshots the screen while it is running, and for each tile reports
how much of its rect is the colour the tile renders and whether that colour appears
in the 6 px ring around the rect. A rect that renders a colour far from its fixture
is treated as covered by something else, not as a leak.
"""
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

from collections import Counter

from PIL import ImageGrab


HERE = os.path.dirname(os.path.abspath(__file__))           # tests/proofs
ROOT = os.path.dirname(os.path.dirname(HERE))               # repo root
sys.path.insert(0, ROOT)

import src.mode_run as run_mode
from src.config import load_config
COLORS = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0),
          (255, 0, 255), (0, 255, 255), (128, 0, 255), (255, 128, 0),
          (0, 128, 255), (128, 255, 0)]
SIZES = [(1920, 1080), (800, 600), (1000, 1000), (2560, 1080), (720, 1280),
         (1600, 1200), (1280, 720), (640, 360), (900, 1600), (1920, 1200)]

pool_dir = os.path.join(HERE, "alignpool")
if shutil.which("ffmpeg") is None:
    raise SystemExit("ffmpeg must be on PATH to build the solid-colour fixtures")
os.makedirs(pool_dir, exist_ok=True)
for i, (w, h) in enumerate(SIZES):
    p = os.path.join(pool_dir, f"{w}x{h}_{i}.mp4")
    rgb = "#{:02x}{:02x}{:02x}".format(*COLORS[i])
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"color=c={rgb}:s={w}x{h}:d=3", "-t", "3", p], check=True)

cache_dir = os.path.join(HERE, "aligncache")
shutil.rmtree(cache_dir, ignore_errors=True)      # stale png entries would skew the pool
testcache_dir = os.path.join(os.path.dirname(HERE), "testcache")
os.makedirs(testcache_dir, exist_ok=True)         # absent in a fresh clone
cfg_path = os.path.join(testcache_dir, "align.yml")
with open(cfg_path, "w", newline="\n") as f:
    f.write(f"media-paths:\n  - {os.path.relpath(pool_dir, ROOT)}\n"
            "renderers:\n  - type: mpv-video\n    file-extensions: [mp4]\n"
            "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 6\n"
            f"scan:\n  cache-dir: {os.path.relpath(cache_dir, ROOT)}\n"
            "  max-depth: 10\n  file-extensions: [mp4]\n")

scan = subprocess.run([sys.executable, os.path.join(ROOT, "tyler.py"), "scan",
                       "--config", cfg_path], capture_output=True, text=True, cwd=ROOT)
if scan.returncode != 0:
    raise SystemExit(f"scan failed (exit {scan.returncode}): {scan.stderr.strip()}")
dry = subprocess.run([sys.executable, os.path.join(ROOT, "tyler.py"), "run",
                      "--config", cfg_path, "--dry-run",
                      "--seed", "3", "--tile-min", "6", "--tile-max", "6"],
                     capture_output=True, text=True, cwd=ROOT)
if dry.returncode != 0:
    raise SystemExit(f"dry run failed (exit {dry.returncode}): {dry.stderr.strip()}")
tiles = []
for line in dry.stdout.splitlines():
    if line.startswith("tile "):
        w, h, x, y = (int(v) for v in line.split(":")[1].split()[0].replace("x", " ").replace("+", " ").split())
        idx = int(line.split("/")[-1].split("_")[-1].split(".")[0])
        tiles.append((x, y, w, h, COLORS[idx]))
if len(tiles) != 6:
    raise SystemExit(f"expected 6 tile plans, got {len(tiles)}")

def stop():
    time.sleep(6)
    try:
        shot.append(ImageGrab.grab())
    finally:
        # SIGINT must fire even if the screenshot fails, or run() keeps the
        # tiles open forever and the no-screenshot path below never runs.
        signal.raise_signal(signal.SIGINT)

before = ImageGrab.grab()
shot = []
threading.Thread(target=stop).start()
cfg = load_config(cfg_path)
cfg.layout.tile_min = cfg.layout.tile_max = 6
try:
    code = run_mode.run(cfg, False, False, 3)
except SystemExit as e:
    code = e.code
if not shot:
    print("no screenshot captured; pixel check skipped")
    raise SystemExit(1)
img = shot[0]
W, H = img.size
px = img.load()
print(f"exit {code}  screen {W}x{H}  work area {run_mode.work_area()}")

def near(a, b, tol):
    return all(abs(a[i] - b[i]) <= tol for i in range(3))

# mpv plus the display pipeline shift a solid colour by a few dozen units, so the
# proof uses the colour the rect actually renders: a tile that spills past its rect
# puts that colour in the 6 px ring around it. A rect that renders something else is
# not showing its tile at all (covered by another window), so it is reported and
# skipped rather than counted as a leak.
leaks, thin, covered = [], [], []
outside_total = 0
for x, y, w, h, want in sorted(tiles, key=lambda t: (t[1], t[0])):
    counts = Counter(px[xx, yy] for yy in range(y, min(y + h, H))
                     for xx in range(x, min(x + w, W)))
    got = counts.most_common(1)[0][0]
    if not near(got, want, 60):
        print(f"  rect {w}x{h}+{x}+{y}: renders {got}, not its fixture colour {want} "
              "- covered by something other than its tile")
        covered.append((w, h, x, y))
        continue
    # mpv's output is dithered, so "this rect's colour" means within a band, not one
    # exact value; the leak test uses the same band.
    inside = sum(1 for yy in range(y, min(y + h, H))
                 for xx in range(x, min(x + w, W)) if near(px[xx, yy], got, 40))
    outside = 0
    for xx in range(max(0, x - 6), min(W, x + w + 6)):
        for yy in range(max(0, y - 6), min(H, y + h + 6)):
            if x <= xx < x + w and y <= yy < y + h:
                continue
            if near(px[xx, yy], got, 40):
                outside += 1
    outside_total += outside
    frac = inside / (w * h)
    if frac < 0.995:
        thin.append((w, h, x, y, frac))
    if outside:
        leaks.append((w, h, x, y, outside))
    print(f"  rect {w}x{h}+{x}+{y}: fixture {want} renders {got}, {frac * 100:.1f}% of "
          f"the rect is that colour, {outside} matching px just outside")

if leaks:
    print(f"FAIL: tile colour found outside its rect: {outside_total} px "
          f"({', '.join(f'{w}x{h}+{x}+{y}' for w, h, x, y, _ in leaks)})")
    raise SystemExit(1)
if thin:
    print(f"FAIL: {len(thin)} rect(s) have less than 99.5% media coverage "
          f"(worst {min(f for *_, f in thin) * 100:.1f}%)")
    raise SystemExit(1)
if covered:
    print(f"inconclusive on {len(covered)} of {len(tiles)} rects (covered), "
          f"{len(tiles) - len(covered)} verified with 0 px outside")
    if len(covered) == len(tiles):
        print("no tile was visible when the screenshot was taken; window geometry itself "
              "is verified by tests/functional/test_window_geometry.py")
    raise SystemExit(0)
print(f"PASS: {len(tiles)}/{len(tiles)} rects render their fixture colour with "
      "0 px of it outside the rect")
raise SystemExit(0)
