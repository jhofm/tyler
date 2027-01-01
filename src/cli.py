"""Command line: the mode argument, its flags and the optional media paths
(docs/tyler-spec.md §4, §5).

Flag *validation* lives here; applying a flag to the config and dispatching to a
mode is `main()` in `tyler.py`.
"""
from __future__ import annotations

import argparse
import os
import sys

from src.config import (
    DEFAULT_CONFIG,
    EXIT_CLI,
    RENDERERS,
    fail,
    plugin_module_name,
    plugin_names,
)


class ArgumentParser(argparse.ArgumentParser):
    """argparse exits 2 on its own errors; the spec requires exit 1."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        fail(EXIT_CLI, message)


def build_parser() -> argparse.ArgumentParser:
    p = ArgumentParser(
        prog="tyler.py",
        description="Fill the primary monitor's work area with looping media tiles.",
    )
    p.add_argument("mode", choices=["scan", "run", "setup"],
                   help="scan: build caches, run: display tiles, "
                        "setup: register/unregister the folder context menu entry")
    p.add_argument(
        "paths", nargs="*", metavar="path",
        help="media directories (or single files, which tile only themselves) to use instead of the config's "
             "media-paths; repeatable",
    )
    p.add_argument(
        "--config", default=None,
        help=f"config file (default {DEFAULT_CONFIG}, created there if absent)",
    )
    p.add_argument("--refresh", action="store_true", help="scan: re-probe every file")
    p.add_argument("--tile-min", type=int, default=None, help="run: minimum tile count")
    p.add_argument("--tile-max", type=int, default=None, help="run: maximum tile count")
    p.add_argument("--seed", type=int, default=None, help="run: seed the RNG")
    p.add_argument("--workers", type=int, default=None,
                   help="scan: how many ffprobe probes to run at once")
    p.add_argument("--dry-run", action="store_true", help="run: print layout and commands, launch nothing")
    p.add_argument("--remove", action="store_true",
                   help="setup: unregister the context-menu entries instead of registering them")
    p.add_argument("--only", action="append", default=None, metavar="RENDERER",
                   help="run: tile only these renderer types, repeatable "
                        "(e.g. mpv-video, mpv-slideshow)")
    p.add_argument("--verbose", action="store_true", help="one line per file / per tile")
    return p


def parse_args(argv: list) -> argparse.Namespace:
    args = build_parser().parse_intermixed_args(argv)
    if args.tile_min is not None and not 1 <= args.tile_min <= 60:
        fail(EXIT_CLI, f"--tile-min must be between 1 and 60 (got {args.tile_min})")
    if args.tile_max is not None and not 2 <= args.tile_max <= 60:
        fail(EXIT_CLI, f"--tile-max must be between 2 and 60 (got {args.tile_max})")
    if args.workers is not None and args.workers < 1:
        fail(EXIT_CLI, f"--workers must be 1 or greater (got {args.workers})")
    if args.only:
        available = plugin_names(RENDERERS)
        known = {plugin_module_name(name) for name in available}
        for name in args.only:
            if plugin_module_name(name) not in known:
                fail(EXIT_CLI, f"--only {name!r} is not a renderer (available: "
                    f"{', '.join(available) or 'none'})")
    return args


def resolve_targets(raws: list | None) -> list | None:
    """Absolute paths of the command-line media arguments, or None if absent.

    Unlike a config entry, a bad command-line path is a CLI error (exit 1) rather
    than a warning: the user typed it and a typo would silently scan nothing.
    Duplicates are dropped, keeping the order of first occurrence.
    """
    if not raws:
        return None
    paths, seen = [], set()
    for raw in raws:
        path = os.path.abspath(os.path.expanduser(raw))
        if not (os.path.isdir(path) or os.path.isfile(path)):
            fail(EXIT_CLI, f"media path does not exist: {raw}")
        key = os.path.normcase(path)
        if key not in seen:
            seen.add(key)
            paths.append(path)
    return paths
