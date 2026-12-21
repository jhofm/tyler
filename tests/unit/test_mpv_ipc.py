"""Unit suite: the mpv IPC plumbing that needs no player (§11c).

The pipe against a live player is exercised in functional/test_exit_key.py; here a
scratch named pipe stands in for one, so the overlapped read/write paths are checked
without launching mpv.
"""
import ctypes
import json
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.mpv_ipc import (ERROR_BROKEN_PIPE, ERROR_OPERATION_ABORTED, IpcClient,
                         QUIT_COMMAND, WAIT_OBJECT_0, _DETACHED, _Operation,
                         _Overlapped, encode, ipc_pipe)

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateNamedPipeW.argtypes = [ctypes.c_wchar_p] + [ctypes.c_ulong] * 6 + [ctypes.c_void_p]
kernel32.CreateNamedPipeW.restype = ctypes.c_void_p
kernel32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                               ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
kernel32.WriteFile.restype = ctypes.c_int
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = ctypes.c_int


class PipeFixture:
    """A byte named pipe this process owns: the server side is the 'player'."""

    def __init__(self, tag: str, buffer: int = 4096, mode: int = 0x03):
        self.name = f"tyler-unit-{os.getpid()}-{tag}"
        self.server = kernel32.CreateNamedPipeW("\\\\.\\pipe\\" + self.name, mode, 0, 1,
                                               buffer, buffer, 0, None)
        if self.server is None or self.server == ctypes.c_void_p(-1).value:
            raise OSError(f"could not create pipe {self.name}: {ctypes.get_last_error()}")

    def feed(self, data: bytes) -> None:
        """Write from the server side, synchronously (no OVERLAPPED involved)."""
        n = ctypes.c_ulong(0)
        kernel32.WriteFile(self.server, data, len(data), ctypes.byref(n), None)

    def client(self) -> IpcClient:
        client = IpcClient(self.name)
        assert client.connect(attempts=1)
        return client

    def close(self) -> None:
        kernel32.CloseHandle(self.server)


class TestEncoding(unittest.TestCase):
    def test_a_command_becomes_one_json_line(self):
        line = encode(("keypress", "n"))
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line)["command"], ["keypress", "n"])

    def test_the_request_id_is_carried_for_reply_matching(self):
        self.assertEqual(json.loads(encode(QUIT_COMMAND, 7))["request_id"], 7)

    def test_quit_is_the_stop_command(self):
        self.assertEqual(json.loads(encode(QUIT_COMMAND))["command"], ["quit"])


class TestPipeNaming(unittest.TestCase):
    def test_the_pipe_is_identified_by_tile_id_and_pid(self):
        self.assertEqual(ipc_pipe("k3x9q2m1"), f"tyler-{os.getpid()}-k3x9q2m1")

    def test_two_ids_never_share_a_pipe(self):
        self.assertNotEqual(ipc_pipe("aaaa1111"), ipc_pipe("bbbb2222"))

    def test_the_client_normalises_to_the_pipe_namespace(self):
        self.assertEqual(IpcClient("tyler-1-0x0").pipe, r"\\.\pipe\tyler-1-0x0")
        self.assertEqual(IpcClient(r"\\.\pipe\tyler-1-0x0").pipe, r"\\.\pipe\tyler-1-0x0")

    def test_a_pipe_that_does_not_exist_does_not_raise(self):
        self.assertFalse(IpcClient("definitely-not-a-tyler-pipe").connect(attempts=1))


class TestReplyMatching(unittest.TestCase):
    def test_event_lines_are_skipped_when_finding_a_reply(self):
        client = IpcClient("unused")
        client.leftover = (b'{"event":"file-loaded"}\n'
                           b'{"data":true,"request_id":3,"error":"success"}\n')
        self.assertEqual(client._reply(3, 0.1),
                         {"data": True, "request_id": 3, "error": "success"})
        self.assertEqual(client.leftover, b"")

    def test_no_reply_arrives_when_the_pipe_closed(self):
        client = IpcClient("unused")
        client.handle = None
        self.assertIsNone(client._reply(1, 0.05))


class TestOverlappedIo(unittest.TestCase):
    """A pending overlapped call must be cancelled and confirmed finished before
    the buffer it targets is freed, and the struct handed to kernel32 must be the
    32-byte OVERLAPPED of winbase.h."""

    def tearDown(self):
        for fixture in getattr(self, "_fixtures", []):
            fixture.close()

    def fixture(self, tag, **kwargs):
        fixture = PipeFixture(tag, **kwargs)
        self._fixtures = getattr(self, "_fixtures", [])
        self._fixtures.append(fixture)
        return fixture

    def test_the_struct_matches_winbase_overlapped(self):
        # Internal, InternalHigh, Offset/OffsetHigh, hEvent = 8+8+8+8 on x64. A
        # shorter struct makes the OS write past the object and read the event
        # handle from outside it.
        self.assertEqual(ctypes.sizeof(_Overlapped), 32)
        over = _Overlapped(12345)
        self.assertEqual((over.internal, over.internal_high, over.offset,
                          over.offset_high, over.event), (0, 0, 0, 0, 12345))

    def test_a_reply_is_read_within_the_timeout(self):
        fixture = self.fixture("read")
        client = fixture.client()
        fixture.feed(b'{"data":1,"request_id":1,"error":"success"}\n')
        self.assertEqual(client.send(("noop",), timeout=0.5),
                         {"data": 1, "request_id": 1, "error": "success"})
        client.close()

    def test_a_timed_out_read_is_cancelled_and_the_pipe_stays_usable(self):
        fixture = self.fixture("cancel")
        client = fixture.client()
        self.assertIsNone(client._read(0.2))          # nothing in the pipe
        self.assertEqual(client._outstanding, [],
                         "the timed-out read was not confirmed finished")
        fixture.feed(b"still here")
        self.assertEqual(client._read(0.5), b"still here")
        client.close()

    def test_a_late_event_does_not_buy_the_reply_another_timeout(self):
        # An event line lands 0.3 s into a 0.4 s reply deadline: the read that
        # follows may only wait the 0.1 s still left, not a whole timeout.
        fixture = self.fixture("deadline")
        client = fixture.client()
        threading.Timer(0.3, lambda: fixture.feed(b'{"event":"property-change"}\n')).start()
        started = time.monotonic()
        reply = client.send(("noop",), timeout=0.4)
        elapsed = time.monotonic() - started
        self.assertIsNone(reply)
        self.assertLess(elapsed, 0.55, f"the reply deadline slipped to {elapsed:.3f}s")
        client.close()

    def test_a_timed_out_write_is_cancelled_and_the_pipe_stays_usable(self):
        # An 8-byte pipe buffer: a 4 KiB write with nobody reading stays pending.
        fixture = self.fixture("write", buffer=8)
        client = fixture.client()
        self.assertFalse(client._write(b"x" * 4096, 0.2))
        self.assertEqual(client._outstanding, [],
                         "the timed-out write was not confirmed finished")
        self.assertTrue(client._write(b"ok", 0.5))
        client.close()

    def test_a_pipe_closing_during_a_pending_read_settles(self):
        # mpv exited while a read was pending: the operation completed with
        # ERROR_BROKEN_PIPE. _settle must confirm that completion and free the
        # buffer and event instead of detaching them until Tyler exits.
        fixture = self.fixture("broken-pipe")
        client = fixture.client()
        mod = sys.modules["src.mpv_ipc"]
        buffer = ctypes.create_string_buffer(64)
        op = _Operation(buffer)
        self.addCleanup(op.release)
        count = ctypes.c_ulong(0)
        # A real pending read: the server side is still open, so ReadFile
        # queues it on the pipe.
        mod.kernel32.ReadFile(client.handle, buffer, len(buffer),
                              ctypes.byref(count), ctypes.byref(op.over))
        fixture.close()      # server side closes: the pending read completes with 109
        # Let the completion land on the event before _settle runs: cancelling
        # a still-pending read would complete it with ERROR_OPERATION_ABORTED
        # instead, settling through the wrong path.
        time.sleep(0.1)
        # The completion really is ERROR_BROKEN_PIPE; a peek queries the
        # operation without consuming the auto-reset event, so _settle's own
        # wait still sees the signal.
        peeked = ctypes.c_ulong(0)
        self.assertFalse(mod.kernel32.GetOverlappedResult(
            client.handle, ctypes.byref(op.over), ctypes.byref(peeked), False))
        self.assertEqual(ctypes.get_last_error(), ERROR_BROKEN_PIPE)
        self.assertTrue(client._settle(op))
        client.close()

    def test_each_operation_waits_on_its_own_event(self):
        # Sharing one event would let a late signal from an abandoned operation
        # wake a later call before that call had finished.
        first, second = _Operation(b"a"), _Operation(b"b")
        self.assertNotEqual(first.event, second.event)
        first.release()
        self.assertIsNone(first.event)

    def test_an_unconfirmed_operation_keeps_its_storage_alive(self):
        """When completion cannot be confirmed the buffer is never released."""
        fixture = self.fixture("detach")
        client = fixture.client()
        detached_before = len(_DETACHED)
        op = _Operation(ctypes.create_string_buffer(64))
        client._settle = lambda _op: False        # a cancellation that never reports back
        client._abandon(op)
        self.assertEqual(len(client._outstanding), 1)
        client.close()
        self.assertEqual(len(_DETACHED), detached_before + 1)
        self.assertIs(_DETACHED[-1], op)
        self.assertIsNotNone(op.storage)
        self.assertIsNotNone(op.over)

    def test_a_connection_with_an_unconfirmed_operation_is_not_reused(self):
        # A timed-out operation whose cancellation could never be confirmed
        # may still read or write this pipe: reusing the handle would let
        # that read consume the next request's reply. connect() refuses the
        # connection; close() stays responsible for detaching it and the
        # handle.
        fixture = self.fixture("refuse")
        client = fixture.client()
        self.assertTrue(client.connect())          # control: nothing outstanding
        op = _Operation(ctypes.create_string_buffer(64))
        client._settle = lambda _op: False         # a cancellation that never reports back
        client._abandon(op)
        self.assertEqual(len(client._outstanding), 1)
        try:
            self.assertFalse(client.connect(attempts=1))
            self.assertIsNone(client.send(QUIT_COMMAND))
        finally:
            client.close()
        self.assertIs(_DETACHED[-1], op)           # close() still cleaned up

    def test_a_send_after_close_does_not_reopen_the_pipe(self):
        # A shutdown worker that outlived stop_all's joins must not bring a
        # closed pipe back to life: close() marks the client closed, and every
        # later send is refused instead of issuing overlapped calls on a pipe
        # the run has finished with.
        fixture = self.fixture("closed")
        client = fixture.client()
        client.close()
        self.assertIsNone(client.send(QUIT_COMMAND))
        self.assertFalse(client.connect(attempts=1))

    def test_close_waits_out_an_in_flight_send(self):
        # The race close_ipc must not lose: a stop worker is still inside
        # send() - an overlapped call in flight - when the run tears the
        # client down. close() takes the same lock, so it waits for that send
        # to finish instead of freeing its buffer under the OS.
        fixture = self.fixture("serialise")
        client = fixture.client()
        in_send = threading.Event()
        finish = threading.Event()
        original_write = client._write

        def slow_write(payload, timeout):
            in_send.set()
            finish.wait(5)
            return original_write(payload, timeout)

        client._write = slow_write
        replies = []
        sender = threading.Thread(target=lambda: replies.append(client.send(QUIT_COMMAND)))
        sender.start()
        self.assertTrue(in_send.wait(5))
        closed = threading.Event()

        def closer():
            client.close()
            closed.set()

        closer_thread = threading.Thread(target=closer)
        closer_thread.start()
        self.assertFalse(closed.wait(0.3),
                         "close() freed the client while a send was still in flight")
        finish.set()
        sender.join(5)
        closer_thread.join(5)
        self.assertTrue(closed.is_set())
        self.assertFalse(sender.is_alive())


class TestSettleDecisionTable(unittest.TestCase):
    """_settle decides on GetOverlappedResult's return value, never the last error.

    A completion that beat the cancel leaves the thread's last error stale;
    deciding via the last error alone would call a finished operation unsettled
    and leak its buffer and event to _DETACHED for the life of the process.
    The error read is ctypes.get_last_error - the value captured for the call
    that just failed (a private kernel32 loaded with use_last_error=True) -
    not a later GetLastError() call another invocation could have overwritten.
    """

    STALE_ERROR = 6        # ERROR_INVALID_HANDLE: a plausible cancel-race leftover

    def setUp(self):
        self.mod = sys.modules["src.mpv_ipc"]
        self.client = IpcClient("tyler-unit-settle-table")

    def _settle_with(self, result_return, last_error):
        """Run the real _settle against mocked win32 results."""
        op = _Operation(b"payload")
        self.addCleanup(op.release)
        with patch.object(self.mod, "CANCEL_SPECIFIC", lambda *args: None), \
             patch.object(self.mod.kernel32, "WaitForSingleObject",
                          lambda *args: WAIT_OBJECT_0), \
             patch.object(self.mod.kernel32, "GetOverlappedResult",
                          lambda *args: result_return), \
             patch.object(ctypes, "get_last_error", lambda: last_error):
            return self.client._settle(op)

    def test_a_nonzero_result_settles_despite_a_stale_error(self):
        # The operation finished (the cancel raced and lost): the return value is
        # the verdict, whatever the stale last error claims.
        self.assertTrue(self._settle_with(1, self.STALE_ERROR))

    def test_an_aborted_operation_settles(self):
        self.assertTrue(self._settle_with(0, ERROR_OPERATION_ABORTED))

    def test_a_broken_pipe_completion_settles(self):
        # The peer exited mid-operation: the read completed with
        # ERROR_BROKEN_PIPE. That is a completion status, not an unknown
        # state - the buffer and event must be freed, not kept alive for
        # the life of the process.
        self.assertTrue(self._settle_with(0, ERROR_BROKEN_PIPE))

    def test_another_failure_leaves_the_operation_unsettled(self):
        self.assertFalse(self._settle_with(0, self.STALE_ERROR))

    def test_an_unsettled_operation_still_reaches_the_detach_bookkeeping(self):
        # The verdicts feed _abandon/close: an unconfirmed operation keeps its
        # storage alive instead of being freed under the OS.
        detached_before = len(_DETACHED)
        op = _Operation(b"payload")
        self.addCleanup(op.release)
        with patch.object(self.mod, "CANCEL_SPECIFIC", lambda *args: None), \
             patch.object(self.mod.kernel32, "WaitForSingleObject",
                          lambda *args: WAIT_OBJECT_0), \
             patch.object(self.mod.kernel32, "GetOverlappedResult",
                          lambda *args: 0), \
             patch.object(ctypes, "get_last_error", lambda: self.STALE_ERROR):
            self.client._abandon(op)
            self.assertEqual(self.client._outstanding, [op])
            self.client.close()
        self.assertEqual(len(_DETACHED), detached_before + 1)
        self.assertIs(_DETACHED[-1], op)
