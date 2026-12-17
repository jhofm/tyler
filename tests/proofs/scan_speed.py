"""Measure scan throughput against `scan.workers` (docs/tyler-spec.md §9d).

Not a unittest: run it from the repo root and read the table it prints.

    python tests/proofs/scan_speed.py [--files 120]

Builds a scratch pool of identical PNGs, times `scan --refresh` with 1, 2, 4 and
8 workers, prints the speedups, then deletes the pool and its cache.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))           # tests/proofs
TESTS = os.path.dirname(HERE)
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

POOL = os.path.join(HERE, "scanpool")
CACHE = os.path.join(HERE, "scanpool_cache")
CONF = os.path.join(HERE, "scan_speed.yml")
FIXTURE = os.path.join(TESTS, "testmedia", "800x600_c.png")
WORKERS = (1, 2, 4, 8)


def build_pool(count: int) -> None:
    if not os.path.isfile(FIXTURE):
        subprocess.run([sys.executable, os.path.join(TESTS, "testtools", "make_media.py")],
                       capture_output=True)
    shutil.rmtree(POOL, ignore_errors=True)
    shutil.rmtree(CACHE, ignore_errors=True)
    os.makedirs(POOL)
    for i in range(count):
        shutil.copy(FIXTURE, os.path.join(POOL, f"f{i:03d}.png"))
    with open(CONF, "w", encoding="utf-8", newline="\n") as f:
        f.write("media-paths:\n  - " + os.path.relpath(POOL, ROOT) + "\n"
                "renderers:\n  - type: mpv-slideshow\n    file-extensions: [png]\n"
                "layout:\n  type: pack\n  min-cell: 60\n  tile-min: 6\n  tile-max: 6\n"
                f"scan:\n  cache-dir: {os.path.relpath(CACHE, ROOT)}\n"
                "  max-depth: 10\n  file-extensions: [png]\n")


def timed_scan(workers: int) -> float:
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "tyler.py"), "scan",
         "--config", CONF, "--refresh", "--workers", str(workers)],
        capture_output=True, text=True, cwd=ROOT)
    elapsed = time.perf_counter() - start
    if proc.returncode != 0:
        raise SystemExit(f"scan failed with {proc.returncode}: {proc.stderr}")
    return elapsed


def main() -> int:
    if not shutil.which("ffprobe"):
        print("ffprobe is not on PATH — the proof cannot run")
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=120, help="size of the scratch pool")
    args = parser.parse_args()
    build_pool(args.files)
    print(f"{args.files} files, {os.cpu_count()} cores detected "
          f"(config default workers: {min(8, os.cpu_count() or 1)})")
    serial = None
    for workers in WORKERS:
        elapsed = timed_scan(workers)
        if serial is None:
            serial = elapsed
            print(f"  workers={workers}: {elapsed:.2f} s (baseline)")
        else:
            print(f"  workers={workers}: {elapsed:.2f} s "
                  f"({serial / elapsed:.1f}x faster than serial)")
    shutil.rmtree(POOL, ignore_errors=True)
    shutil.rmtree(CACHE, ignore_errors=True)
    os.remove(CONF)
    return 0


if __name__ == "__main__":
    sys.exit(main())
