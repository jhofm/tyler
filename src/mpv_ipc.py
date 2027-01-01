"""JSON IPC for a running tile (docs/tyler-spec.md §12b).

Every mpv tile is launched with `--input-ipc-server=<name>`, so mpv creates a
Windows named pipe. tyler writes one JSON command per line to that pipe, which
lets a key press, a playlist command or a property change reach a tile without
going through the OS keyboard.

The connection is lazy: the pipe is opened the first time a command is sent, so
a run that is never interrupted opens nothing. Reads are overlapped with a
deadline — a wedged player cannot stall the exit-key handler. Standard library only.
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
ERROR_BROKEN_PIPE = 109
ERROR_SUCCESS = 0
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258

CONNECT_ATTEMPTS = 20
CONNECT_DELAY = 0.05
REPLY_TIMEOUT = 1.0
CANCEL_SETTLE = 1.0        # how long to wait for a cancelled operation to settle
READ_CHUNK = 4096
QUIT_COMMAND = ("quit",)


def seek_command(percent) -> tuple:
    """The IPC command that moves a tile's play position by `percent` percent.

    Negative steps backward (§12e). `relative-percent` measures the step against
    the file's total duration, so a tile sitting at 50 % lands at 40 % after
    `seek_command(-10)`. Measured on this machine (mpv 0.42): the reply is
    `{"data": null, "error": "success"}`, and the target snaps back to the
    previous keyframe - a fixture file whose default GOP left it one keyframe
    at 0 made every seek land at 0, which is why the test fixtures now encode
    with `-g 2` (docs/mpv-reference.md).
    """
    return ("seek", percent, "relative-percent")

# Completion statuses that confirm the OS is done with an operation's buffer
# and OVERLAPPED: the operation was cancelled, or it finished with
# ERROR_BROKEN_PIPE because the peer exited mid-operation. Any other error
# from GetOverlappedResult is a failure to query the operation, not a
# completion, and leaves its state unknown.
_SETTLED_COMPLETIONS = frozenset({ERROR_OPERATION_ABORTED, ERROR_BROKEN_PIPE})


def ipc_pipe(tile_id: str) -> str:
    """The named pipe a tile's IPC endpoint lives on (§11c).

    Tile identity is the TileRegistry's per-instance id (src/tiles.py) - a fresh
    pseudorandom string drawn for every spawn - qualified by the tyler pid so two
    runs on one screen never share a pipe. Every id is unique, so no two mpv
    processes ever own one name, even when a relayout tile's rect origin (§12d)
    coincides with a live old tile's.
    """
    return f"tyler-{os.getpid()}-{tile_id}"

# A private kernel32 loaded with use_last_error=True: ctypes captures the
# thread's last error right after every call this DLL makes, so
# ctypes.get_last_error() reads the error of the call that just failed. A
# GetLastError() function called later can see an error some other call left
# behind - a pending operation judged failed, or a failed one judged pending,
# on a stale value - and release the event or buffer under the OS.
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                 ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                 ctypes.c_void_p]
kernel32.CreateEventW.restype = ctypes.c_void_p
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = ctypes.c_bool
kernel32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                              ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
kernel32.ReadFile.restype = ctypes.c_bool
kernel32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                               ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
kernel32.WriteFile.restype = ctypes.c_bool
kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
kernel32.WaitForSingleObject.restype = ctypes.c_ulong
kernel32.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.POINTER(ctypes.c_ulong), ctypes.c_bool]
kernel32.GetOverlappedResult.restype = ctypes.c_bool
kernel32.CancelIo.argtypes = [ctypes.c_void_p]
kernel32.CancelIo.restype = ctypes.c_bool
# CancelIoEx cancels one specific operation; it is absent on some systems, in
# which case the whole-handle CancelIo is used (one call is in flight at a time,
# so it cancels the same thing).
try:
    kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = ctypes.c_bool
    CANCEL_SPECIFIC = kernel32.CancelIoEx
except AttributeError:
    CANCEL_SPECIFIC = None

INVALID = ctypes.c_void_p(-1).value
PIPE_PREFIX = r"\\.\pipe" + "\\"     # the literal namespace prefix \\.\pipe\


class _Overlapped(ctypes.Structure):
    """The OVERLAPPED struct as winbase.h defines it.

    `internal`/`internal_high` are not decoration: kernel32 writes the operation's
    completion state into them and reads `hEvent` at offset 24. Declaring only the
    last three fields makes the struct 16 bytes on x64 instead of 32, so every call
    hands the OS a 16-byte object it writes 16 bytes past - and takes the event
    handle from memory outside the struct.
    """
    _fields_ = [("internal", ctypes.c_size_t),
                ("internal_high", ctypes.c_size_t),
                ("offset", ctypes.c_ulong),
                ("offset_high", ctypes.c_ulong),
                ("event", ctypes.c_void_p)]

    def __init__(self, event, offset: int = 0, offset_high: int = 0):
        # Zero-initialised: the OS fills internal/internal_high and expects a
        # clean struct at the start of every operation.
        super().__init__(0, 0, offset, offset_high, event)


class _Operation:
    """One overlapped call and everything the OS may still touch.

    Every call gets its *own* event: a signal from an abandoned operation can
    then never wake the wait of a later one, and the storage an unconfirmed
    operation points at stays referenced by this object for as long as it is
    kept.
    """
    __slots__ = ("over", "event", "storage")

    def __init__(self, storage):
        self.event = kernel32.CreateEventW(None, False, False, None)
        self.over = _Overlapped(self.event)
        self.storage = storage

    def release(self) -> None:
        """The OS is finished with this operation: nothing references its storage."""
        if self.event:
            kernel32.CloseHandle(self.event)
            self.event = None
        self.over = None
        self.storage = None


# Operations whose completion could never be confirmed. They are deliberately
# never freed: Windows may still write into their buffer at any time.
_DETACHED = []


def encode(command, request_id: int = 0) -> bytes:
    """One IPC line for `command`, e.g. ("keypress", "q") -> b'{"command":[...]}\n'."""
    return (json.dumps({"command": list(command), "request_id": request_id}) + "\n").encode()


class IpcClient:
    """One connection to one tile's IPC pipe.

    `send` and `close` serialise on the client's lock. A shutdown worker can
    still be inside `send` - with an overlapped call in flight - when the run
    tears the client down, and freeing its buffer, or closing the pipe, under
    an operation the OS has not confirmed finished is exactly the
    use-after-free the `_DETACHED` guard exists to prevent. close() therefore
    waits the in-flight send out, and a send that starts after close() is
    refused instead of reopening a pipe the run has finished with.

    A connection left with an operation whose cancellation could not be
    confirmed is refused the same way: `connect()` returns `False` while
    `_outstanding` is nonempty, so a late read can never consume the next
    request's reply; `close()` settles or detaches those operations and
    closes the handle.
    """

    def __init__(self, pipe: str):
        self.pipe = pipe if pipe.startswith(PIPE_PREFIX) else PIPE_PREFIX + pipe
        self.handle = None
        self.leftover = b""
        self.request_id = 0
        self._outstanding = []   # timed-out operations whose storage must stay alive
        self._lock = threading.RLock()
        self._closed = False

    def connect(self, attempts: int = CONNECT_ATTEMPTS, delay: float = CONNECT_DELAY) -> bool:
        """Open the pipe; mpv creates it shortly after the tile starts."""
        with self._lock:
            if self._closed:
                return False
            if self.handle is not None:
                # An operation whose cancellation could not be confirmed may
                # still be reading or writing this pipe: reusing the handle
                # would let that read consume the next request's reply (or a
                # late write interleave with the next command). Refuse the
                # connection; close() settles or detaches the operation and
                # closes the handle.
                return not self._outstanding
            for _ in range(attempts):
                handle = kernel32.CreateFileW(self.pipe, GENERIC_READ | GENERIC_WRITE, 0,
                                             None, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, None)
                if handle is not None and handle != INVALID:
                    self.handle = handle
                    return True
                time.sleep(delay)
            return False

    def send(self, command, timeout: float = REPLY_TIMEOUT):
        """Send `command` and return its reply, or None if none arrived.

        mpv interleaves its own event messages on the same pipe, so the reply is
        found by its request_id rather than by being the next line.

        The lock is held for the whole call: the operation's buffers stay owned
        by this call until it returns or its timeout cancels and confirms them,
        so close() - waiting on the same lock - can never free storage Windows
        may still touch. The call stays bounded by its own timeouts, so a wedged
        player cannot stall the close either.
        """
        with self._lock:
            if self._closed:
                return None
            if not self.connect():
                return None
            self.request_id += 1
            payload = encode(command, self.request_id)
            if not self._write(payload, timeout):
                return None
            return self._reply(self.request_id, timeout)

    def close(self) -> None:
        """Close the pipe, keeping any storage Windows may still write to alive.

        Waits out an in-flight send first (the same lock), so the operation it
        issued is cancelled and confirmed - or detached - before the handle goes
        away. A send that starts after this returns is refused: `_closed`.
        """
        with self._lock:
            self._closed = True
            for op in list(self._outstanding):
                if self._settle(op):
                    op.release()
                else:
                    # Cancellation was requested but never confirmed: the handle goes
                    # away, so this operation's buffer and struct stay referenced here
                    # for the life of the process rather than being freed under it.
                    _DETACHED.append(op)
            self._outstanding.clear()
            if self.handle is not None:
                kernel32.CloseHandle(self.handle)
                self.handle = None
            self.leftover = b""

    def _settle(self, op) -> bool:
        """Cancel `op` and confirm the OS is finished with its struct and storage.

        A timed-out overlapped call is still in flight: the OS may write into the
        buffer (or payload) and signal the event after this call's frame is gone.
        The cancellation's completion is delivered to *that operation's* event, so
        waiting for it is the confirmation. `CancelIoEx` cancels one operation; it
        is not exported by every kernel32, so `CancelIo` (the one call this thread
        has outstanding) is the fallback. A cancel that reports failure means the
        call already finished, which is also confirmation.
        """
        if op.over is None:
            return True
        if CANCEL_SPECIFIC is not None:
            CANCEL_SPECIFIC(self.handle, ctypes.byref(op.over))
        else:
            kernel32.CancelIo(self.handle)
        if kernel32.WaitForSingleObject(op.event, int(CANCEL_SETTLE * 1000)) != WAIT_OBJECT_0:
            return False
        done = ctypes.c_ulong(0)
        # The return value is the only trustworthy signal: a successful call means
        # the operation finished, whatever the thread's last error says. A
        # completion that beat the cancel leaves a stale error behind, and reading
        # it here would judge a finished operation unsettled.
        if kernel32.GetOverlappedResult(self.handle, ctypes.byref(op.over),
                                        ctypes.byref(done), False):
            return True
        # A failed call whose error is a completion status confirms the OS is
        # done with `op.over` and the buffer it pointed at: the operation was
        # aborted (we cancelled it), or it finished with ERROR_BROKEN_PIPE
        # because the peer exited mid-operation. Any other error (e.g. a bad
        # handle) is a failure to query the operation and leaves its state
        # unknown. The error read is the one captured for this call
        # (use_last_error), not a later GetLastError() some other call could
        # have overwritten.
        return ctypes.get_last_error() in _SETTLED_COMPLETIONS

    def _abandon(self, op) -> None:
        """Called when a read/write timed out: settle it, or keep its storage alive."""
        if self._settle(op):
            op.release()
        else:
            self._outstanding.append(op)

    def _write(self, payload: bytes, timeout: float) -> bool:
        op = _Operation(payload)
        if op.event is None:
            return False
        count = ctypes.c_ulong(0)
        if kernel32.WriteFile(self.handle, payload, len(payload),
                              ctypes.byref(count), ctypes.byref(op.over)):
            op.release()
            return count.value == len(payload)
        if ctypes.get_last_error() != ERROR_IO_PENDING:
            op.release()
            return False
        if kernel32.WaitForSingleObject(op.event, int(timeout * 1000)) != WAIT_OBJECT_0:
            self._abandon(op)
            return False
        ok = bool(kernel32.GetOverlappedResult(self.handle, ctypes.byref(op.over),
                                             ctypes.byref(count), False))
        op.release()
        return ok

    def _reply(self, request_id: int, timeout: float):
        """Scan the pipe for the line answering `request_id`, skipping event lines.

        One monotonic deadline governs every read: a read always gets the time
        *left*, so an event line arriving right before the deadline cannot buy the
        reply another whole timeout (§12b).
        """
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self.leftover:
                line, self.leftover = self.leftover.split(b"\n", 1)
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reply, dict) and reply.get("request_id") == request_id:
                    return reply
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            chunk = self._read(remaining)
            if chunk is None:
                return None          # pipe closed: the tile has exited
            self.leftover += chunk

    def _read(self, timeout: float) -> bytes | None:
        buffer = ctypes.create_string_buffer(READ_CHUNK)
        op = _Operation(buffer)
        if op.event is None:
            return None
        count = ctypes.c_ulong(0)
        if not kernel32.ReadFile(self.handle, buffer, len(buffer),
                                 ctypes.byref(count), ctypes.byref(op.over)):
            if ctypes.get_last_error() != ERROR_IO_PENDING:
                op.release()
                return None
            if kernel32.WaitForSingleObject(op.event, int(timeout * 1000)) != WAIT_OBJECT_0:
                self._abandon(op)
                return None
            if not kernel32.GetOverlappedResult(self.handle, ctypes.byref(op.over),
                                               ctypes.byref(count), False):
                op.release()
                return None
        if count.value == 0:
            op.release()
            return None
        data = buffer.raw[:count.value]
        op.release()
        return data
