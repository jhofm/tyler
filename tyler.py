#!/usr/bin/env python3
"""tyler V1 — pack the primary monitor's work area with borderless tiles.

Implements docs/tyler-spec.md. This file is the entry point: it parses the command line,
loads the config and dispatches to the mode. Each mode is a module of its own:

    src/scan.py   probe media with ffprobe, write one cache file per top directory
    src/run.py    pick n weighted tiles, pack the work area, launch one window each

Shared plumbing: src/config.py (config structure, defaults, validation),
src/media.py (the tile model, media-path resolution), src/cache.py (cache naming and
CSV rows), src/cli.py (argument parsing). Plugins live in src/renderers/ and
src/layouts/; the two mpv renderers share src/renderers/_mpv_base.py.

An optional second argument names a media directory (or one of its files) and
overrides the config's media-paths: `run <path>` scans that directory first, then
tiles it, so a first run needs no edited config file.

Each tile is launched by the renderer whose `file-extensions` matches its file and
whose `claims()` accepts it — `.gif` is claimed by both mpv renderers, and whether
the file moves decides which one gets it.
Exit codes (spec §5): 0 ok, 1 CLI, 2 config, 3 nothing to work with / bad layout,
4 missing binary or plugin, 5 runtime failure after the relaunch budget.
"""
from __future__ import annotations

import sys

from src.cli import parse_args, resolve_target
from src.config import (
    EXIT_CLI,
    EXIT_OK,
    ConfigError,
    ensure_default_config,
    fail,
    load_config,
    plugin_module_name,
    resolve_workers,
    warn,
)
from src.run import run
from src.scan import scan


def main(argv: list) -> int:
    # The CLI speaks UTF-8 (spec §9). A redirected stdout defaults to the
    # locale's legacy code page on Windows, so one filename outside that page
    # would raise UnicodeEncodeError mid-print - with `scan --verbose` after
    # some probes ran but before the cache write, losing the directory's
    # results. Windows console streams are already UTF-8, so reconfiguring
    # them is a no-op there.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    target = resolve_target(args.path)
    try:
        if args.config is None:
            path, created = ensure_default_config()
            if created:
                warn(f"created the default config at {path} — fill in media-paths, "
                     "or give a directory as the second argument (tyler.py run <path>)")
        else:
            path = args.config
        cfg = load_config(path, media_paths=[target] if target else None)
        if args.workers is not None:
            if args.mode == "scan" or target:
                cfg.scan.workers = resolve_workers(args.workers, "--workers")
            else:
                warn("--workers is a scan-mode flag; run without a path does not scan")
        if args.mode == "scan":
            if args.dry_run:
                warn("--dry-run is a run-mode flag; ignored by scan")
            if args.tile_min is not None or args.tile_max is not None:
                warn("--tile-min/--tile-max are run-mode flags; ignored by scan")
            if args.only:
                warn("--only is a run-mode flag; ignored by scan")
            return scan(cfg, args.refresh, args.verbose)
        if args.refresh and not target:
            warn("--refresh is a scan-mode flag; run mode only reads caches")
        if args.tile_min is not None:
            cfg.layout.tile_min = args.tile_min
        if args.tile_max is not None:
            cfg.layout.tile_max = args.tile_max
        if cfg.layout.tile_min > cfg.layout.tile_max:
            fail(EXIT_CLI, f"--tile-min {cfg.layout.tile_min} is greater than "
                f"--tile-max {cfg.layout.tile_max}")
        kept = None
        if args.only:
            wanted = {plugin_module_name(name) for name in args.only}
            kept = [r for r in cfg.renderers if plugin_module_name(r.type) in wanted]
            if not kept:
                fail(EXIT_CLI, "--only matches none of the configured renderers "
                     f"(configured: {', '.join(r.type for r in cfg.renderers)})")
        if target:
            # Scan with the original config; --only applies to tile selection.
            scan(cfg, args.refresh, args.verbose)
        if kept is not None:
            cfg.renderers = kept
        return run(cfg, args.dry_run, args.verbose, args.seed)
    except ConfigError as e:
        fail(e.code, str(e))


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        # Ctrl+C during scan or dry-run: caches are written per top directory,
        # so work already done is kept (§8). Run mode installs its own handler.
        print("\ntyler: interrupted", file=sys.stderr)
        sys.exit(EXIT_OK)
