"""Thread-safe registry of spawned mpv tiles: the single source of truth.

Every mpv instance tyler spawns gets a pseudorandom alphanumeric id at
`register()` time - before Popen - and this registry is the only authority on
that instance's handles (process, window, IPC) and its lifecycle state. Tile
identity never comes from geometry (a relayout re-packs the same work area, so
origins repeat across generations) or from window titles (which collide the
same way), and a pipe name built from an id is unguessable - mpv's IPC server
has no authentication.

Concurrency model: **Lock, not Queued.** The workload is sparse mutations plus
synchronous reads from a handful of threads (the main loop registers and
retires; stop/kill workers need a tile's process and IPC client the instant
Q arrives). One mutex with microsecond critical sections hands readers live
values; a queue would turn every read into a round-trip or a stale snapshot,
and a stale handle is the exact failure this registry exists to prevent. The
lock is held only for dictionary work - never for I/O, never around caller
code - and no public method calls another while holding it (internals use the
lock-free `_require`), so the design is deadlock-free by construction.

State machine (GONE is absence: `retire()` removes the entry, so a retired
tile's hwnd/pid stop counting as tyler's in window checks):

    register() --> SPAWNING --attach_process()--> RUNNING --mark_stopping()--> STOPPING
                   |                                 |                            |
                   +---------------- retire() from any state ----------------------+
"""
from __future__ import annotations

import secrets
import string
import threading
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

DEFAULT_TILE_ID_LENGTH = 8
_TILE_ID_ALPHABET = string.ascii_lowercase + string.digits


class TileState(Enum):
    """Lifecycle of one spawned tile. GONE is absence: retire() removes the entry."""

    SPAWNING = "spawning"  # registered, Popen not attached yet
    RUNNING = "running"    # process attached and (presumably) alive
    STOPPING = "stopping"  # quit/terminate issued; the process may still be up


class RegistryError(Exception):
    """Base for every registry misuse."""


class TileExists(RegistryError):
    """`register()` was handed an id another live tile already holds."""


class UnknownTile(RegistryError):
    """An operation named a tile id the registry does not hold - never registered, or retired."""


class IllegalTransition(RegistryError):
    """A state-machine step the tile's current state does not allow."""


class PidInUse(RegistryError):
    """`attach_process()` hit a pid another live tile already owns.

    Almost always a dead tile that was never retired whose pid Windows reused.
    Raised loudly instead of silently attributing windows to the wrong tile -
    the class of bug pid-based lookup is most prone to.
    """


@dataclass(frozen=True)
class Tile:
    """One registry entry, as handed to callers.

    Frozen: a record handed out is a point-in-time snapshot - later registry
    updates never mutate it, and it cannot be mutated by accident. Everything
    except `id` and `state` stays None until discovered (`hwnd`) or attached
    (`proc`, `ipc`).
    """

    id: str
    state: TileState
    pid: int | None = None
    proc: Any = None          # subprocess.Popen
    hwnd: int | None = None   # window handle, discovered after spawn
    ipc: Any = None           # mpv_ipc.IpcClient


def new_tile_id(length: int = DEFAULT_TILE_ID_LENGTH) -> str:
    """A pseudorandom alphanumeric id drawn from the CSPRNG.

    Unpredictable on purpose: ids become part of IPC pipe names, and a
    guessable pipe name would let any local process drive playback through
    mpv's unauthenticated IPC server.
    """
    return "".join(secrets.choice(_TILE_ID_ALPHABET) for _ in range(length))


class TileRegistry:
    """id -> Tile under one mutex. Module docstring: model, state machine, deadlock rule."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tiles: dict[str, Tile] = {}

    # -- lifecycle ---------------------------------------------------------

    def register(self, tile_id: str | None = None,
                 id_length: int = DEFAULT_TILE_ID_LENGTH) -> str:
        """Create a SPAWNING entry and return its id.

        Call this *before* Popen, so a failure mid-spawn cannot orphan state
        and the id is available for the pipe name. With `tile_id` given the id
        is used verbatim (a live duplicate raises TileExists); otherwise the
        registry tries up to 128 draws before raising RegistryError. The check
        and insert happen under the same lock, so concurrent registrations
        cannot collide.
        """
        with self._lock:
            if tile_id is None:
                if id_length < 1:
                    raise ValueError("id_length must be positive")
                for _ in range(128):
                    candidate = new_tile_id(id_length)
                    if candidate not in self._tiles:
                        tile_id = candidate
                        break
                else:
                    raise RegistryError("could not allocate a unique tile id after 128 attempts")
            elif tile_id in self._tiles:
                raise TileExists(f"tile id already live: {tile_id!r}")
            self._tiles[tile_id] = Tile(id=tile_id, state=TileState.SPAWNING)
            return tile_id

    def attach_process(self, tile_id: str, proc: Any) -> None:
        """Attach the child process (SPAWNING -> RUNNING) and record its pid.

        The pid must not belong to another live tile, or the registry would be
        asserting two owners for one pid (PidInUse).
        """
        with self._lock:
            tile = self._require(tile_id)
            if tile.state is not TileState.SPAWNING:
                raise IllegalTransition(
                    f"{tile_id}: attach_process needs SPAWNING, tile is {tile.state.value}")
            pid = proc.pid
            for other in self._tiles.values():
                if other.pid == pid and other.id != tile_id:
                    raise PidInUse(
                        f"pid {pid} already belongs to live tile {other.id!r} - "
                        f"retire it first (dead tile whose pid was reused?)")
            self._tiles[tile_id] = replace(tile, state=TileState.RUNNING, pid=pid, proc=proc)

    def mark_stopping(self, tile_id: str) -> None:
        """Record that quit/terminate was issued (SPAWNING|RUNNING -> STOPPING)."""
        with self._lock:
            tile = self._require(tile_id)
            if tile.state is TileState.STOPPING:
                raise IllegalTransition(f"{tile_id}: already stopping")
            self._tiles[tile_id] = replace(tile, state=TileState.STOPPING)

    def retire(self, tile_id: str) -> None:
        """Remove the entry - the only way a tile becomes GONE.

        Allowed from any state: a failed spawn retires from SPAWNING, a
        crashed tile retires from RUNNING, a finished shutdown from STOPPING.
        After this the id is Unknown and its hwnd/pid stop counting as tyler's.
        """
        with self._lock:
            self._require(tile_id)
            del self._tiles[tile_id]

    # -- handles -----------------------------------------------------------

    def attach_ipc(self, tile_id: str, ipc: Any) -> None:
        """Record the tile's IPC client. Allowed in any state."""
        with self._lock:
            tile = self._require(tile_id)
            self._tiles[tile_id] = replace(tile, ipc=ipc)

    def set_hwnd(self, tile_id: str, hwnd: int) -> None:
        """Record the tile's discovered window handle. Allowed in any state.

        Cross-tile uniqueness is deliberately not enforced: HWND values are
        recycled aggressively, and a stale hwnd on a not-yet-retired tile
        would make the check fire spuriously during relayout churn.
        """
        with self._lock:
            tile = self._require(tile_id)
            self._tiles[tile_id] = replace(tile, hwnd=hwnd)

    # -- reads -------------------------------------------------------------

    def get(self, tile_id: str) -> Tile:
        """Snapshot of one entry; UnknownTile if absent."""
        with self._lock:
            return self._require(tile_id)

    def live(self) -> list[Tile]:
        """Snapshots of every entry, as of one instant."""
        with self._lock:
            return list(self._tiles.values())

    def ids(self) -> list[str]:
        """Every live tile id."""
        with self._lock:
            return list(self._tiles)

    def hwnds(self) -> set[int]:
        """Every hwnd the registry knows about - the 'is this window tyler's?' set."""
        with self._lock:
            return {t.hwnd for t in self._tiles.values() if t.hwnd is not None}

    def pids(self) -> set[int]:
        """Every pid the registry knows about."""
        with self._lock:
            return {t.pid for t in self._tiles.values() if t.pid is not None}

    def find_by_hwnd(self, hwnd: int) -> str | None:
        """The id of the entry holding `hwnd`, if any (arbitrary under HWND reuse)."""
        with self._lock:
            for tile_id, tile in self._tiles.items():
                if tile.hwnd == hwnd:
                    return tile_id
            return None

    def find_by_pid(self, pid: int) -> str | None:
        """The id of the entry holding `pid`, if any."""
        with self._lock:
            for tile_id, tile in self._tiles.items():
                if tile.pid == pid:
                    return tile_id
            return None

    def __len__(self) -> int:
        with self._lock:
            return len(self._tiles)

    def __contains__(self, tile_id: object) -> bool:
        with self._lock:
            return tile_id in self._tiles

    # -- internals: callers must already hold the lock ----------------------

    def _require(self, tile_id: str) -> Tile:
        tile = self._tiles.get(tile_id)
        if tile is None:
            raise UnknownTile(tile_id)
        return tile