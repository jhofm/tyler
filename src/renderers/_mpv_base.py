"""Shared behaviour of every mpv-based tile renderer (docs/tyler-spec.md §11, §13).

The leading underscore makes this a shared module, not a plugin: config discovery
skips modules starting with `_` (config.plugin_names), so it never appears in the
`renderers` list or the generated default config.

Core assigns `renderer.options` from the config entry (defaults from
`get_default_config()`, then the file's overrides), so a renderer reads its own
keys without extra arguments.

Only the flags and the file list differ between mpv renderers; geometry, launch
and shutdown are identical, so they live here.
"""
import os
import random
import subprocess

from src.config import warn
from src.media import Rect
from src.mpv_ipc import IpcClient, ipc_pipe

# Microsoft CreateProcessW refuses a command line longer than 32,767 UTF-16
# code units. A slideshow tile can easily exceed that if every slide is passed
# as a positional argv entry, so the base renderer measures the command that
# `Popen` would actually build and switches to a generated playlist file.
MAX_COMMAND_LENGTH = 32767


def _utf16_length(argv) -> int:
    """Length of the command line subprocess passes to CreateProcessW."""
    return len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2


# A relayout tile launches here first (§12d). mpv clamps --geometry to the
# Windows coordinate limit (measured: a rect at +100000 lands at 32767), so a
# staged window is created off any real desktop and can never be seen above
# the old layout, even when the replacement later fails. The size stays the
# real one: Windows silently enlarges windows below the tile floor, and the
# reveal move that puts the window on its rect must not resize it.
STAGE_CORNER = 32767


def staged_rect(rect) -> Rect:
    """The off-screen launch rect of a relayout tile: real size, corner place."""
    return Rect(STAGE_CORNER, STAGE_CORNER, rect.w, rect.h)


# Every mpv tile gets these: no user config, no terminal, no UI, no border or
# title bar, square corners, no taskbar entry, silent.
BASE_FLAGS = (
    "--no-config",
    "--terminal=no",
    "--msg-level=all=error",
    "--osc=no",
    "--cursor-autohide=always",
    "--border=no",
    "--title-bar=no",
    "--window-corners=donotround",
    "--show-in-taskbar=no",
    "--mute=yes",
)


class MpvRenderer:
    """Launch and terminate one mpv window per tile."""

    def __init__(self):
        self.options = {}

    @staticmethod
    def get_default_config() -> dict:
        """Config keys this renderer accepts, with their default values."""
        raise NotImplementedError("a renderer must declare its own config keys")

    def validate(self, options: dict) -> None:
        """Check this renderer's own values; raise ValueError on an unusable one."""

    def claims(self, item) -> bool:
        """Whether this renderer will actually play `item`.

        Extension matching alone is not enough when two renderers claim the same
        extension (§13.3): the first entry that matches the extension and accepts
        the file wins. Returning True is the default.
        """
        return True

    def shared_extensions(self) -> set:
        """Extensions this renderer knowingly shares with another renderer (§13.3).

        A renderer that lists an extension here takes only part of the files that
        carry it and lets `claims()` decide per file. Config validation suppresses
        the duplicate-extension warning only when **both** renderers say so; it
        never calls `claims()` on a synthetic file, so a predicate that reads
        `item.width` or its own options cannot break the config load.
        """
        return set()

    def group(self, items: list) -> list:
        """Split the media this renderer claims into tile-sized groups.

        One media per tile is the default; a slideshow renderer chunks images that
        share an aspect ratio. Each group becomes one tile.
        """
        return [[item] for item in items]

    def extra_flags(self) -> list:
        """Renderer-specific flags, placed between --geometry and the media."""
        return []

    def files(self, item) -> list:
        """The media for this tile: one path, or a slideshow playlist."""
        return [item.path] + list(getattr(item, "slides", ()))

    def _base_command(self, item, rect, cfg, tile_id: str) -> list:
        """The argv up to the media, shared by the normal and playlist command.

        `tile_id` is the registry's per-instance id (src/tiles.py, §12d): a fresh
        pseudorandom string drawn for every spawn, so the pipe name is unique even
        when a relayout tile's rect origin coincides with a live old tile's. The
        window title stays the rect origin - diagnostic only, never an identity.
        """
        return (
            [cfg.mpv_path]
            + list(BASE_FLAGS)
            + [
                f"--geometry={rect.w}x{rect.h}+{rect.x}+{rect.y}",
                f"--title=tyler-{rect.x}x{rect.y}",
                # §11c: tyler talks to the tile over this pipe instead of injecting
                # keystrokes into the desktop
                f"--input-ipc-server={ipc_pipe(tile_id)}",
            ]
            + self.extra_flags()
        )

    @staticmethod
    def _playlist_path(rect, cfg, tile_id: str) -> str:
        """A per-tile playlist path under the configured cache directory.

        `tile_id` keeps a relayout tile's playlist file distinct from a
        still-running old tile at the same rect origin (§12d).
        """
        stem = f"temp_playlist_{os.getpid()}_{rect.x}_{rect.y}_{tile_id}"
        return os.path.join(cfg.scan.cache_dir, f"{stem}.m3u")

    @staticmethod
    def _remove_playlist(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            warn(f"could not remove temp playlist {path}: {exc}")

    @staticmethod
    def cleanup(proc) -> None:
        """Remove the temp playlist associated with a launched tile, if any."""
        path = getattr(proc, "tyler_playlist", None)
        if not path:
            return
        MpvRenderer._remove_playlist(path)
        try:
            proc.tyler_playlist = None
        except Exception:
            pass

    def _write_playlist(self, files: list, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                for line in files:
                    fh.write(line + "\n")
        except OSError as exc:
            self._remove_playlist(path)
            raise OSError(f"could not write playlist {path}: {exc}") from exc

    def command(self, item, rect, cfg, tile_id: str, *, staged: bool = False) -> list:
        """The exact argv for one tile; used by --dry-run and by launch().

        Positional media entries are preferred because nothing has to be written
        to disk. When the serialized command would exceed Windows' CreateProcess
        limit, the slide list is moved into a temporary playlist file. `tile_id`
        is the registry's per-instance id (§12d).

        `staged` places the window at the staging corner instead of `rect`
        (§12d): a relayout tile launches off-screen and is moved onto its
        rect once every replacement window is up.
        """
        if staged:
            rect = staged_rect(rect)
        base = self._base_command(item, rect, cfg, tile_id)
        files = self.files(item)
        if len(files) > 1:
            # A slideshow (playlist) tile: start at a random slide, so a
            # relayout shows a different opening slide (§13.2). Single-file
            # tiles have no index to rotate.
            offset = random.randint(0, len(files) - 1)
            files = files[offset:] + files[:offset]
        full = base + files
        if _utf16_length(full) < MAX_COMMAND_LENGTH:
            return full

        playlist = self._playlist_path(rect, cfg, tile_id)
        return base + [f"--playlist={playlist}"]

    def ipc(self, tile_id: str) -> IpcClient:
        """The client for a tile's pipe; `run` uses it to address the tile (§12b)."""
        return IpcClient(ipc_pipe(tile_id))

    def launch(self, item, rect, cfg, tile_id: str, *, staged: bool = False):
        cmd = self.command(item, rect, cfg, tile_id, staged=staged)
        playlist = None
        for arg in cmd:
            if arg.startswith("--playlist="):
                playlist = arg[len("--playlist="):]
                break

        proc = None
        try:
            if playlist:
                self._write_playlist(self.files(item), playlist)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if playlist:
                proc.tyler_playlist = playlist
            return proc
        except BaseException:
            if proc is not None:
                self.terminate(proc)
            if playlist:
                self._remove_playlist(playlist)
            raise

    def terminate(self, proc) -> None:
        poll = getattr(proc, "poll", None)
        if poll is None or poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

        self.cleanup(proc)