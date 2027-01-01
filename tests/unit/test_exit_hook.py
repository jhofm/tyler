"""Unit suite: the key dispatch layer and the hook callback (docs/tyler-spec.md §11b).

No media, no mpv: the dispatch is exercised with stub handles, and the hook
callback is invoked directly with a fabricated KBDLLHOOKSTRUCT so the
swallow/pass-through decision is checked without any real key press.
"""
import ctypes
import io
import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.exit_hook import (
    KeyboardHook,
    KeyDispatch,
    KeyEvent,
    LLKHF_INJECTED,
    LLKHF_UP,
    QUIT_COMMAND,
    VK_ESCAPE,
    VK_Q,
)

user32 = ctypes.windll.user32


class Handle:
    """A process stand-in: `poll()` returns None while alive, an int once stopped."""

    def __init__(self, alive=True):
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


class StubRenderer:
    def __init__(self, fail_times=0, always_fail=False):
        self.calls = 0
        self.fail_times = fail_times
        self.always_fail = always_fail

    def terminate(self, handle):
        self.calls += 1
        if self.always_fail or self.calls <= self.fail_times:
            raise RuntimeError("renderer refused to terminate")
        handle.alive = False


class StubIpc:
    """A pipe stand-in: records every command sent to it.

    `on_send` mimics mpv exiting in response to a command, so a stop attempt can
    be checked without waiting for a real player.
    """

    def __init__(self, replies=None, never_open=False, on_send=None):
        self.sent = []
        self.replies = list(replies or [{"error": "success"}])
        self.never_open = never_open
        self.on_send = on_send
        self.closed = False

    def send(self, command):
        self.sent.append(tuple(command))
        if self.never_open:
            return None
        if self.on_send is not None:
            self.on_send()
        return self.replies[min(len(self.sent) - 1, len(self.replies) - 1)]

    def close(self):
        self.closed = True


class FailingIpc:
    """A pipe that will not open: `send` burns the connect-retry budget and
    replies nothing, like IpcClient.send does when CreateFileW never succeeds.

    The delay mirrors the real client's CONNECT_ATTEMPTS * CONNECT_DELAY
    (20 * 0.05 s = 1 s): the per-tile cost that, paid serially, pushes six
    tiles past the ~5 s shutdown target (§15 item 9).
    """

    def __init__(self, delay=1.0):
        self.delay = delay
        self.sent = 0
        self.closed = False

    def send(self, command):
        self.sent += 1
        time.sleep(self.delay)
        return None

    def close(self):
        self.closed = True


class SlowSendIpc:
    """A pipe whose send() blocks for `delay`, recording whether close() ever
    ran while the send was still in flight.

    The delay outlasts stop_all's join slack, so the worker is still inside
    send() when stop_all returns: the straggler close_ipc must wait out before
    releasing the pipe - the race a timed-out join would otherwise lose.
    """

    def __init__(self, delay):
        self.delay = delay
        self.in_send = False
        self.closed = False
        self.closed_in_send = False

    def send(self, command):
        self.in_send = True
        time.sleep(self.delay)
        self.in_send = False
        return {"error": "success"}

    def close(self):
        self.closed = True
        if self.in_send:
            self.closed_in_send = True


class SlowTerminateRenderer:
    """terminate() refuses the first `fail_times` calls, then takes `delay`
    seconds before stopping the handle.

    The refusals exhaust the stop worker's attempts, so the tile reaches the
    post-deadline fallback; the delay then measures how the fallback issues
    termination: serially on the main thread the delays stack per tile,
    concurrently every survivor is signalled at once (§15 item 9).
    """

    def __init__(self, delay, fail_times=3):
        self.delay = delay
        self.fail_times = fail_times
        self.calls = 0

    def __call__(self, handle):
        self.terminate(handle)

    def terminate(self, handle):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("renderer refused to terminate")
        time.sleep(self.delay)
        handle.alive = False


class BlockingRenderer:
    """terminate() blocks until the test releases it; `entered` says it started.

    The cancellation hand-off proof: a stop worker sits inside terminate when
    the cancel predicate fires, so the group's joins are abandoned with the
    tile still running and handed back as failed.
    """

    def __init__(self, release):
        self.release = release
        self.entered = threading.Event()

    def terminate(self, handle):
        self.entered.set()
        self.release.wait(timeout=10)
        handle.alive = False


class TestDispatch(unittest.TestCase):
    def test_unknown_instance_is_not_an_error(self):
        # A tile may already be gone when stop() is called; that is success.
        self.assertTrue(KeyDispatch().stop("no-such-tile"))

    def test_stopping_an_already_dead_handle_succeeds_without_calling_terminate(self):
        stub = StubRenderer()
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(alive=False), stub.terminate, "tile 1")
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(stub.calls, 0)

    def test_a_dead_handle_still_gets_cleanup(self):
        stub = StubRenderer()
        dispatch = KeyDispatch()
        handle = Handle(alive=False)
        cleaned = []
        dispatch.add_instance(1, handle, stub.terminate, "tile 1",
                              cleanup=lambda handle_: cleaned.append(handle_))
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(stub.calls, 0)
        self.assertEqual(cleaned, [handle])

    def test_a_tile_exiting_after_quit_gets_cleanup(self):
        dispatch = KeyDispatch(retry_attempts=1, quit_wait=0.01)
        handle = Handle(alive=True)
        ipc = StubIpc(on_send=lambda: setattr(handle, "alive", False))
        cleaned = []
        dispatch.add_instance(1, handle, StubRenderer().terminate, "tile 1", ipc,
                              cleanup=lambda handle_: cleaned.append(handle_))
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(cleaned, [handle])

    def test_a_refusing_handle_is_retried_then_reported(self):
        dispatch = KeyDispatch(retry_attempts=3)
        stub = StubRenderer(always_fail=True)
        dispatch.add_instance(1, Handle(alive=True), stub.terminate, "tile 1")
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            stopped = dispatch.stop(1)
        finally:
            sys.stderr = original
        self.assertFalse(stopped)
        self.assertEqual(stub.calls, 3)
        self.assertIn("after 3 attempts", err.getvalue())

    def test_a_handle_that_fails_once_is_stopped_on_the_retry(self):
        dispatch = KeyDispatch(retry_attempts=3)
        stub = StubRenderer(fail_times=1)
        handle = Handle(alive=True)
        dispatch.add_instance(1, handle, stub.terminate, "tile 1")
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(stub.calls, 2)
        self.assertFalse(handle.alive)

    def test_broadcast_reaches_every_instance(self):
        dispatch = KeyDispatch()
        stubs = [StubRenderer() for _ in range(4)]
        handles = [Handle(alive=True) for _ in range(4)]
        for i, (stub, handle) in enumerate(zip(stubs, handles), 1):
            dispatch.add_instance(i, handle, stub.terminate, f"tile {i}")
        self.assertEqual(dispatch.stop_all(), [])
        self.assertEqual([stub.calls for stub in stubs], [1, 1, 1, 1])
        self.assertTrue(all(not handle.alive for handle in handles))

    def test_unicast_touches_only_the_named_instance(self):
        dispatch = KeyDispatch()
        stubs = [StubRenderer() for _ in range(3)]
        handles = [Handle(alive=True) for _ in range(3)]
        for i, (stub, handle) in enumerate(zip(stubs, handles), 1):
            dispatch.add_instance(i, handle, stub.terminate, f"tile {i}")
        self.assertTrue(dispatch.unicast(2, lambda instance: instance.terminate(instance.handle)))
        self.assertEqual([stub.calls for stub in stubs], [0, 1, 0])
        self.assertFalse(dispatch.unicast(99, lambda instance: None))

    def test_a_tile_with_a_pipe_is_quit_command_before_the_process(self):
        renderer = StubRenderer()
        handle = Handle(alive=True)
        ipc = StubIpc(on_send=lambda: setattr(handle, "alive", False))
        dispatch = KeyDispatch()
        dispatch.add_instance(1, handle, renderer.terminate, "tile 1", ipc)
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(ipc.sent, [QUIT_COMMAND])
        self.assertEqual(renderer.calls, 0, "the process handle was touched unnecessarily")

    def test_a_pipe_that_will_not_open_falls_back_to_terminate(self):
        # Each attempt still tries the pipe first, so a dead pipe is retried too.
        renderer = StubRenderer(fail_times=1)
        handle = Handle(alive=True)
        ipc = StubIpc(never_open=True)
        dispatch = KeyDispatch(retry_attempts=2)
        dispatch.add_instance(1, handle, renderer.terminate, "tile 1", ipc)
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(ipc.sent, [QUIT_COMMAND, QUIT_COMMAND])
        self.assertEqual(renderer.calls, 2)
        self.assertFalse(handle.alive)

    def test_a_rejected_quit_reply_falls_back_to_terminate(self):
        # mpv answers a bad command with {"error": "error"}: a truthy reply is not a
        # quit the player accepted, so terminate must run on the same attempt.
        ipc = StubIpc(replies=[{"error": "error"}])
        renderer = StubRenderer()
        handle = Handle(alive=True)
        dispatch = KeyDispatch()
        dispatch.add_instance(1, handle, renderer.terminate, "tile 1", ipc)
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(ipc.sent, [QUIT_COMMAND])
        self.assertEqual(renderer.calls, 1, "the fallback never ran")
        self.assertFalse(handle.alive)

    def test_an_accepted_quit_that_does_not_exit_is_terminated(self):
        ipc = StubIpc()                       # replies success; nothing actually exits
        renderer = StubRenderer()
        handle = Handle(alive=True)
        dispatch = KeyDispatch(quit_wait=0.05)
        dispatch.add_instance(1, handle, renderer.terminate, "tile 1", ipc)
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(ipc.sent, [QUIT_COMMAND])
        self.assertEqual(renderer.calls, 1, "the handle was left running")
        self.assertFalse(handle.alive)

    def test_a_quit_command_that_raises_is_terminated_on_the_same_attempt(self):
        ipc = StubIpc(on_send=lambda: 1 / 0)
        renderer = StubRenderer()
        handle = Handle(alive=True)
        dispatch = KeyDispatch()
        dispatch.add_instance(1, handle, renderer.terminate, "tile 1", ipc)
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            self.assertTrue(dispatch.stop(1))
        finally:
            sys.stderr = original
        self.assertEqual(renderer.calls, 1)
        self.assertFalse(handle.alive)

    def test_a_dead_tile_is_sent_nothing(self):
        ipc = StubIpc()
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(alive=False), StubRenderer().terminate, "tile 1", ipc)
        self.assertTrue(dispatch.stop(1))
        self.assertEqual(ipc.sent, [])

    def test_unicast_command_reaches_one_pipe(self):
        ipcs = [StubIpc() for _ in range(3)]
        dispatch = KeyDispatch()
        for i, ipc in enumerate(ipcs, 1):
            dispatch.add_instance(i, Handle(), StubRenderer().terminate, f"tile {i}", ipc)
        self.assertTrue(dispatch.send(2, ("keypress", "n")))
        self.assertEqual([ipc.sent for ipc in ipcs], [[], [("keypress", "n")], []])
        self.assertFalse(dispatch.send(9, ("quit",)))

    def test_broadcast_command_reaches_every_pipe(self):
        ipcs = [StubIpc() for _ in range(3)]
        dispatch = KeyDispatch()
        for i, ipc in enumerate(ipcs, 1):
            dispatch.add_instance(i, Handle(), StubRenderer().terminate, f"tile {i}", ipc)
        self.assertEqual(dispatch.send_all(("keypress", "n")), [])
        self.assertEqual([ipc.sent for ipc in ipcs], [[("keypress", "n")]] * 3)

    def test_seek_steps_only_the_seekable_tiles(self):
        """§12e: LEFT/RIGHT address only the tiles whose renderer declared them
        seekable; a slideshow tile's pipe is never written to."""
        video1, video2, slide = StubIpc(), StubIpc(), StubIpc()
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(), StubRenderer().terminate, "tile 1",
                              video1, seekable=True)
        dispatch.add_instance(2, Handle(), StubRenderer().terminate, "tile 2",
                              video2, seekable=True)
        dispatch.add_instance(3, Handle(), StubRenderer().terminate, "tile 3", slide)
        self.assertEqual(dispatch.seek(-10.0), [])
        # No `data` in the stub replies, so the wrap read falls back to the
        # relative-percent seek; the slideshow tile is never asked.
        reads = [("get_property", "time-pos"), ("get_property", "duration")]
        self.assertEqual(video1.sent, reads + [("seek", -10.0, "relative-percent")])
        self.assertEqual(video2.sent, reads + [("seek", -10.0, "relative-percent")])
        self.assertEqual(slide.sent, [])

    def test_get_property_returns_the_data_value(self):
        """§12f: the messenger reads `time-pos` through get_property."""
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(), StubRenderer().terminate, "tile 1",
                              StubIpc(replies=[{"data": 12.5, "error": "success"}]))
        self.assertEqual(dispatch.get_property(1, "time-pos"), 12.5)
        self.assertEqual(dispatch.instances[1].ipc.sent, [("get_property", "time-pos")])

    def test_seek_wraps_past_the_beginning(self):
        """§12e: LEFT at 0:05 in a 1 h video with a 2 % interval seeks to
        about 00:58:53, not 0 - the step wraps around the end."""
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(), StubRenderer().terminate, "tile 1",
                              StubIpc(replies=[{"data": 5.0, "error": "success"},
                                                {"data": 3600.0, "error": "success"},
                                                {"error": "success"}]),
                              seekable=True)
        self.assertEqual(dispatch.seek(-2.0), [])
        self.assertEqual(dispatch.instances[1].ipc.sent,
                         [("get_property", "time-pos"),
                          ("get_property", "duration"),
                          ("seek", 3533.0, "absolute")])

    def test_seek_wraps_past_the_end(self):
        """RIGHT past the end wraps to the beginning, not the last frame."""
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(), StubRenderer().terminate, "tile 1",
                              StubIpc(replies=[{"data": 3590.0, "error": "success"},
                                                {"data": 3600.0, "error": "success"},
                                                {"error": "success"}]),
                              seekable=True)
        self.assertEqual(dispatch.seek(2.0), [])
        self.assertEqual(dispatch.instances[1].ipc.sent[-1],
                         ("seek", 62.0, "absolute"))

    def test_seek_reports_the_seekable_tiles_that_got_no_reply(self):
        """A tile whose pipe will not open is reported like `send_all` does;
        a non-seekable tile is not reported even though it was never asked."""
        dead = StubIpc(never_open=True)
        dispatch = KeyDispatch()
        dispatch.add_instance(1, Handle(), StubRenderer().terminate, "tile 1",
                              dead, seekable=True)
        dispatch.add_instance(2, Handle(), StubRenderer().terminate, "tile 2", StubIpc())
        self.assertEqual(dispatch.seek(10.0), ["tile 1"])

    def test_close_ipc_releases_every_client(self):
        ipcs = [StubIpc() for _ in range(2)]
        dispatch = KeyDispatch()
        for i, ipc in enumerate(ipcs, 1):
            dispatch.add_instance(i, Handle(), StubRenderer().terminate, f"tile {i}", ipc)
        dispatch.close_ipc()
        self.assertTrue(all(ipc.closed for ipc in ipcs))

    def test_replaced_instance_is_the_one_stopped(self):
        # A relaunched tile keeps its id; the dispatch must use the new handle.
        dispatch = KeyDispatch()
        old_stub = StubRenderer(always_fail=True)
        dispatch.add_instance(1, Handle(alive=True), old_stub.terminate, "tile 1")
        new_stub = StubRenderer()
        new_handle = Handle(alive=True)
        dispatch.add_instance(1, new_handle, new_stub.terminate, "tile 1")
        self.assertTrue(dispatch.stop(1))
        self.assertFalse(new_handle.alive)
        self.assertEqual(old_stub.calls, 0)

    def test_six_tiles_with_dead_pipes_stop_within_the_shutdown_budget(self):
        # §15 item 9: every player is gone ~5 s after Ctrl+C. A pipe that
        # will not open costs a second per tile (the real client's connect
        # retry budget); serially, six tiles take six seconds or more, so
        # stop_all fans the attempts out over threads and caps them with one
        # shared deadline. Four tiles terminate cleanly, two refuse: the
        # returned labels are exactly the refusals, and the total stays
        # inside the ~5 s budget plus slack.
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(6)]
        renderers = ([StubRenderer() for _ in range(4)]
                     + [StubRenderer(always_fail=True) for _ in range(2)])
        ipcs = [FailingIpc() for _ in range(6)]
        for i, (handle, renderer, ipc) in enumerate(zip(handles, renderers, ipcs), 1):
            dispatch.add_instance(i, handle, renderer.terminate, f"tile {i}", ipc)
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            started = time.monotonic()
            failed = dispatch.stop_all()
            elapsed = time.monotonic() - started
        finally:
            sys.stderr = original
        self.assertEqual(failed, ["tile 5", "tile 6"],
                         "the failed labels are not exactly the refusing tiles")
        self.assertLess(elapsed, 5.5,
                        "stop_all exceeded the ~5 s shutdown target (§15 item 9)")
        self.assertTrue(all(not handle.alive for handle in handles[:4]),
                        "a tile with a working terminate was left running")
        self.assertTrue(all(handle.alive for handle in handles[4:]),
                        "a refusing tile was reported as stopped")
        self.assertEqual([ipc.sent for ipc in ipcs[:4]], [1, 1, 1, 1],
                         "the quit over IPC was not attempted on every clean tile")

    def test_stop_group_stops_exactly_the_named_instances(self):
        # The relayout retires its old batch through stop_group (§12d): the
        # named instances are stopped, the unnamed one is left alone.
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(3)]
        stubs = [StubRenderer() for _ in range(3)]
        for i, (handle, stub) in enumerate(zip(handles, stubs), 1):
            dispatch.add_instance(i, handle, stub.terminate, f"tile {i}")
        self.assertEqual(dispatch.stop_group([1, 3]), [])
        self.assertFalse(handles[0].alive)
        self.assertFalse(handles[2].alive)
        self.assertTrue(handles[1].alive,
                        "an instance outside the group was stopped")

    def test_stop_group_reports_the_ids_that_refused(self):
        dispatch = KeyDispatch()
        good = Handle(alive=True)
        refusing = Handle(alive=True)
        dispatch.add_instance(1, good, StubRenderer().terminate, "tile 1")
        dispatch.add_instance(2, refusing, StubRenderer(always_fail=True).terminate,
                              "tile 2")
        dispatch.add_instance(3, Handle(alive=True), StubRenderer().terminate, "tile 3")
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            failed = dispatch.stop_group([1, 2, 3])
        finally:
            sys.stderr = original
        self.assertEqual(failed, [2], "the refusing tile is not exactly the failure")
        self.assertFalse(good.alive)
        self.assertTrue(refusing.alive)
        # Failed ids stay tracked in dispatch so the final shutdown retries them.
        self.assertIn(2, dispatch.instances)

    def test_stop_group_ignores_unknown_ids(self):
        # A tile may already be gone when the relayout retires its batch.
        dispatch = KeyDispatch()
        self.assertEqual(dispatch.stop_group(["no-such-tile"]), [])

    def test_stop_group_terminates_survivors_concurrently(self):
        # The same fan-out proof as stop_all's fallback, for a group: three
        # survivors with a 0.4 s teardown each finish together, not serially
        # (three delays stacked on the calling thread).
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(3)]
        for i, handle in enumerate(handles, 1):
            dispatch.add_instance(i, handle, SlowTerminateRenderer(delay=0.4),
                                  f"tile {i}")
        started = time.monotonic()
        failed = dispatch.stop_group([1, 2, 3])
        elapsed = time.monotonic() - started
        self.assertEqual(failed, [])
        self.assertTrue(all(not handle.alive for handle in handles))
        self.assertLess(elapsed, 1.0,
                        "stop_group terminated the survivors serially (§15 item 9)")

    def test_stop_group_cancellation_hands_off_the_alive_instances(self):
        # §12d: a stop request that lands while the relayout retires its old
        # batch (or rolls fresh tiles back) ends the group stop within one
        # join slice - the tiles whose stops are in flight come back as
        # failed, still tracked, for the shutdown that follows the press,
        # instead of being waited out here while everything stays up.
        release = threading.Event()
        self.addCleanup(release.set)
        dispatch = KeyDispatch()
        clean = Handle(alive=True)
        stuck = Handle(alive=True)
        blocking = BlockingRenderer(release)
        dispatch.add_instance(1, clean, StubRenderer().terminate, "tile 1")
        dispatch.add_instance(2, stuck, blocking.terminate, "tile 2")
        fired = threading.Event()
        result = {}

        def run_stop():
            result["failed"] = dispatch.stop_group([1, 2], cancel=fired.is_set)

        thread = threading.Thread(target=run_stop)
        thread.start()
        try:
            # Tile 1 stops cleanly and tile 2's worker is inside terminate;
            # then the stop request fires.
            deadline = time.monotonic() + 5.0
            while ((clean.alive or not blocking.entered.is_set())
                   and time.monotonic() < deadline):
                time.sleep(0.01)
            fired.set()
            fired_at = time.monotonic()
            thread.join(timeout=2.0)
            handoff = time.monotonic() - fired_at
        finally:
            release.set()
        self.assertFalse(thread.is_alive(), "the cancellation-aware join did not end")
        self.assertEqual(result.get("failed"), [2],
                         "the in-flight stop was not handed off as failed")
        self.assertLess(handoff, 1.0,
                        "the hand-off waited the group out instead of one slice")
        self.assertFalse(clean.alive)
        self.assertTrue(stuck.alive, "a handed-off tile must stay tracked as running")
        self.assertIn(2, dispatch.instances,
                      "a handed-off tile lost its instance before the shutdown")

    def test_stop_all_with_a_past_deadline_terminates_without_attempts(self):
        # mode_run.py measures the shutdown deadline from the stop request, so a
        # shutdown that runs after that window (a retirement that outlived
        # the press) starts no attempt at all: the past-deadline termination
        # fan-out stops every survivor, and a worker that never got to run
        # does not print an attempt error for it.
        dispatch = KeyDispatch(retry_attempts=3)
        stub = StubRenderer()
        handle = Handle(alive=True)
        dispatch.add_instance(1, handle, stub.terminate, "tile 1")
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            failed = dispatch.stop_all(deadline=time.monotonic() - 1.0)
        finally:
            sys.stderr = original
        self.assertEqual(failed, [])
        self.assertFalse(handle.alive)
        self.assertEqual(stub.calls, 1,
                         "the termination fan-out should be the only stop issued")
        self.assertEqual(err.getvalue(), "",
                         "a zero-attempt stop printed an attempt error")

    def test_the_fallback_terminates_every_survivor_at_once(self):
        # §15 item 9: a termination issued serially on the main thread stacks
        # each stuck player's teardown delay on top of the last - one player
        # can eat the whole shutdown target before the next tile is even
        # signalled. The fallback issues every survivor's terminate
        # concurrently and reaps within one shared window.
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(3)]
        for i, handle in enumerate(handles, 1):
            dispatch.add_instance(i, handle, SlowTerminateRenderer(delay=0.4),
                                  f"tile {i}")
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            started = time.monotonic()
            failed = dispatch.stop_all()
            elapsed = time.monotonic() - started
        finally:
            sys.stderr = original
        self.assertEqual(failed, [],
                         "a survivor the fallback terminated was reported as failed")
        self.assertTrue(all(not handle.alive for handle in handles),
                        "a survivor was left running")
        self.assertLess(elapsed, 1.0,
                        "the fallback terminated the survivors serially (§15 item 9)")

    def test_close_ipc_waits_out_a_stop_worker_still_sending(self):
        # stop_all joins its workers only as far as the shared deadline
        # allows; this worker's send outlasts even that, so it is still
        # inside the pipe when stop_all returns. close_ipc must wait it out
        # before closing the client: freeing the buffers under an overlapped
        # call the OS has not confirmed finished is the use-after-free the
        # client's _DETACHED guard exists to prevent (§12b).
        dispatch = KeyDispatch()
        ipc = SlowSendIpc(delay=4.5)
        handle = Handle(alive=True)
        dispatch.add_instance(1, handle, StubRenderer().terminate, "tile 1", ipc)
        started = time.monotonic()
        dispatch.stop_all()
        dispatch.close_ipc()
        elapsed = time.monotonic() - started
        self.assertTrue(ipc.closed)
        self.assertFalse(ipc.closed_in_send,
                         "the pipe was closed while a stop worker was still sending")
        self.assertGreaterEqual(elapsed, 4.5,
                                "close_ipc did not wait the straggler worker out")
        self.assertLess(elapsed, 7.0,
                        "close_ipc waited longer than its own budget")


class TestKeyBinding(unittest.TestCase):
    def test_only_bound_keys_are_consumed(self):
        dispatch = KeyDispatch()
        seen = []
        dispatch.bind(VK_ESCAPE, lambda event, d: seen.append(event.key))
        self.assertTrue(dispatch.handle(KeyEvent(VK_ESCAPE, True)))
        self.assertFalse(dispatch.handle(KeyEvent(0x41, True)))
        self.assertEqual(seen, [VK_ESCAPE])

    def test_key_up_is_not_dispatched(self):
        dispatch = KeyDispatch()
        seen = []
        dispatch.bind(VK_ESCAPE, lambda event, d: seen.append(event.key))
        self.assertFalse(dispatch.handle(KeyEvent(VK_ESCAPE, False)))
        self.assertEqual(seen, [])

    def test_a_raising_handler_does_not_kill_the_loop(self):
        dispatch = KeyDispatch()
        dispatch.bind(VK_ESCAPE, lambda event, d: 1 / 0)
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            consumed = dispatch.handle(KeyEvent(VK_ESCAPE, True))
        finally:
            sys.stderr = original
        self.assertTrue(consumed)
        self.assertIn("handler for key", err.getvalue())

    def test_escape_handler_stops_every_tile(self):
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(3)]
        for i, handle in enumerate(handles, 1):
            dispatch.add_instance(i, handle, StubRenderer().terminate, f"tile {i}")
        dispatch.bind(VK_ESCAPE, lambda event, d: d.stop_all())
        dispatch.handle(KeyEvent(VK_ESCAPE, True))
        self.assertTrue(all(not handle.alive for handle in handles))

    def test_the_q_handler_stops_every_tile(self):
        """run() binds Q to the same handler as ESC (§12a)."""
        dispatch = KeyDispatch()
        handles = [Handle(alive=True) for _ in range(3)]
        for i, handle in enumerate(handles, 1):
            dispatch.add_instance(i, handle, StubRenderer().terminate, f"tile {i}")
        dispatch.bind(VK_Q, lambda event, d: d.stop_all())
        dispatch.handle(KeyEvent(VK_Q, True))
        self.assertTrue(all(not handle.alive for handle in handles))


class TestHookCallback(unittest.TestCase):
    """The callback is invoked two ways: by the OS through a real key press, and
    directly with a fabricated KBDLLHOOKSTRUCT for the swallow/pass-through rules."""

    def _call(self, hook, vk, flags=0, ncode=0):
        # KBDLLHOOKSTRUCT is vkCode, scanCode, flags, time, extraInfo.
        record = (ctypes.c_uint32 * 5)(vk, 0, flags, 0, 0)
        return hook.callback(ncode, 0, ctypes.addressof(record))

    def test_hook_install_and_uninstall_round_trip(self):
        hook = KeyboardHook(KeyDispatch())
        self.assertTrue(hook.install())
        self.assertTrue(hook.installed)
        hook.uninstall()
        self.assertFalse(hook.installed)
        self.assertIsNone(hook.handle)
        self.assertIsNone(hook._thread)

    def test_install_is_idempotent(self):
        hook = KeyboardHook(KeyDispatch())
        hook.install()
        thread = hook._thread
        self.assertTrue(hook.install())
        self.assertIs(hook._thread, thread)
        hook.uninstall()
        hook.uninstall()

    def test_a_real_key_press_reaches_the_callback(self):
        """Proves the pump thread is live: without it the OS never calls the
        callback, and a bound key would fall through to the focused window.

        The injected key is Q, not ESC. `keybd_event` puts the press on the
        system keyboard stream, so a terminal host that uses ESC as "abort"
        (an agent harness, vim, a readline shell with escape bindings) reacts to
        it and tears the test process down before the hook's swallow matters -
        the crash this suite used to hit. Q is bound in production too, so the
        test still exercises a real tyler key.
        """
        dispatch = KeyDispatch()
        events = []
        dispatch.bind(VK_Q, lambda event, d: events.append(event))
        hook = KeyboardHook(dispatch)
        try:
            self.assertTrue(hook.install())
            user32.keybd_event(VK_Q, 0, 0, 0)
            user32.keybd_event(VK_Q, 0, 2, 0)
            deadline = time.time() + 1.0
            while time.time() < deadline and not events:
                time.sleep(0.05)
            self.assertEqual(len(events), 1, "the hook did not see the injected press")
            self.assertTrue(events[0].down)
            self.assertTrue(hook.handled >= 1)
        finally:
            hook.uninstall()

    def test_a_bound_key_is_swallowed_on_press_and_release(self):
        """Nonzero suppresses the event, 0 passes it to the next hook and then the
        keyboard. A bound key must be stopped, an unbound one must not: the opposite
        returns would silence every keystroke on the machine except ESC and Q."""
        dispatch = KeyDispatch()
        dispatch.bind(VK_ESCAPE, lambda event, d: d.stop_all())
        hook = KeyboardHook(dispatch)
        hook.install()
        try:
            self.assertNotEqual(self._call(hook, VK_ESCAPE), 0)              # down: swallowed
            self.assertNotEqual(self._call(hook, VK_ESCAPE, LLKHF_UP), 0)    # up: swallowed too
            self.assertEqual(self._call(hook, 0x41), 0)                      # unbound: forwarded
            self.assertEqual(self._call(hook, 0x41, LLKHF_UP), 0)            # unbound, up
        finally:
            hook.uninstall()

    def test_a_non_key_hook_call_is_forwarded(self):
        """nCode < 0 (HC_TEST and friends) is not a key event, so it must not be
        suppressed, whatever key code travels with it."""
        dispatch = KeyDispatch()
        seen = []
        dispatch.bind(VK_ESCAPE, lambda event, d: seen.append(event.key))
        hook = KeyboardHook(dispatch)
        hook.install()
        try:
            self.assertEqual(self._call(hook, VK_ESCAPE, ncode=-1), 0)
        finally:
            hook.uninstall()
        self.assertEqual(seen, [], "a non-key hook call fired the handler")

    def test_a_callback_that_raises_forwards_the_key(self):
        """A broken dispatch must not swallow keys it cannot classify."""
        class Broken:
            def __contains__(self, key):
                raise RuntimeError("dispatch unavailable")

        hook = KeyboardHook(Broken())
        hook.install()
        err = io.StringIO()
        original = sys.stderr
        sys.stderr = err
        try:
            value = self._call(hook, VK_ESCAPE)
        finally:
            sys.stderr = original
            hook.uninstall()
        self.assertEqual(value, 0)
        self.assertIn("keyboard hook callback failed", err.getvalue())

    def test_a_key_event_is_flagged_as_injected(self):
        dispatch = KeyDispatch()
        events = []
        dispatch.bind(VK_ESCAPE, lambda event, d: events.append(event))
        hook = KeyboardHook(dispatch)
        hook.install()
        try:
            self._call(hook, VK_ESCAPE, LLKHF_INJECTED)
        finally:
            hook.uninstall()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].injected)
        self.assertTrue(events[0].down)

    def test_a_hook_that_was_never_installed_uninstalls_quietly(self):
        hook = KeyboardHook(KeyDispatch())
        hook.uninstall()
        self.assertFalse(hook.installed)
        self.assertIsNone(hook.handle)


if __name__ == "__main__":
    unittest.main()
