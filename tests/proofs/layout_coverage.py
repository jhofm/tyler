"""Spec §15 acceptance run against the real CLI: the fixture config, one dry run,
and the geometry numbers the spec quotes.

Run from the repo root:  python tests/proofs/layout_coverage.py
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))           # tests/proofs
ROOT = os.path.dirname(os.path.dirname(HERE))               # repo root
sys.path.insert(0, ROOT)

import src.run as run_mode
from src.config import load_config
from src.media import top_dirs

CFG = os.path.join(HERE, "layout_coverage_cfg.yml")
W, H, ox, oy = run_mode.work_area()
# run mode needs a cache; build it from the fixtures first
scan = subprocess.run([sys.executable, os.path.join(ROOT, "tyler.py"), "scan", "--config", CFG],
                      capture_output=True, text=True, cwd=ROOT)
if scan.returncode != 0:
    raise SystemExit(f"scan failed (exit {scan.returncode}): {(scan.stderr or scan.stdout).strip()}")


def dry(seed):
    p = subprocess.run([sys.executable, os.path.join(ROOT, "tyler.py"), "run",
                        "--config", CFG, "--dry-run", "--seed", str(seed),
                        "--tile-min", "6", "--tile-max", "6"],
                       capture_output=True, text=True, cwd=ROOT)
    return p.returncode, p.stdout


code, out = dry(42)
header = next(l for l in out.splitlines() if l.startswith("layout"))
tiles = [l for l in out.splitlines() if l.startswith("tile ")]
rects, paths, kinds = [], [], []
for line in tiles:
    m = re.match(r"tile \d+: (\d+)x(\d+)\+(\d+)\+(\d+)", line)
    w, h, x, y = (int(v) for v in m.groups())
    path = line.split(maxsplit=5)[5]
    slideshow = re.fullmatch(r"(.*)   \[slideshow of \d+ slides\]", path)
    kind = "slideshow" if slideshow else "single"
    if slideshow:
        path = slideshow.group(1)
    rects.append((x, y, w, h))
    paths.append(path)
    kinds.append(kind)

print(f"work area {W}x{H} at origin ({ox},{oy})  exit {code}  {header}")
print("tiles:", len(rects))
inside = all(x >= ox and y >= oy and x + w <= ox + W and y + h <= oy + H
             for x, y, w, h in rects)
disjoint = all(not (max(a[0], b[0]) < min(a[0] + a[2], b[0] + b[2]) and
                    max(a[1], b[1]) < min(a[1] + a[3], b[1] + b[3]))
               for i, a in enumerate(rects) for b in rects[i + 1:])
area = sum(w * h for _, _, w, h in rects)
minside = min(min(w, h) for _, _, w, h in rects)
print(f"inside work area: {inside}  pairwise disjoint: {disjoint}  "
      f"distinct paths: {len(set(paths)) == len(paths)}  "
      f"coverage {area / (W * H) * 100:.1f}%  min side {minside}")

cfg = load_config(CFG)
pool = {i.path: (i.width, i.height)
        for i in run_mode.load_pool(cfg, top_dirs(cfg.media_paths),
                                   run_mode.renderer_instances(cfg))}
worst = 0.0
for (x, y, w, h), p in zip(rects, paths):
    iw, ih = pool[p]
    worst = max(worst, abs(w / h - iw / ih) / (iw / ih))
print(f"worst ratio deviation {worst * 100:.2f}%  kinds {set(kinds)}")

def seeded_layout(seed):
    code, output = dry(seed)
    if code != 0:
        raise SystemExit(f"dry run for seed {seed} failed (exit {code})")
    return [line for line in output.splitlines() if line.startswith(("layout ", "tile "))]


print("seed 7 identical twice:", seeded_layout(7) == seeded_layout(7))
