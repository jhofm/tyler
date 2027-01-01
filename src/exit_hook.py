"""Key handling for running tiles (docs/tyler-spec.md §12a).

`run` installs a low-level keyboard hook (WH_KEYBOARD_LL) so ESC or Q closes
every tile no matter which window has focus: the mpv windows cover the terminal,
so the terminal cannot receive Ctrl+C until the user clicks back to it.

Q exists because ESC is not always deliverable: terminal hosts that watch for
ESC (agent harnesses, vim-style shells) consume it before tyler's hook ever
sees it, and a test that injects ESC aborts the session that is running it. Q
is the key tyler can bind, press and prove (§12a).

The hook is a *dispatch layer*, not an ESC special case. `bind(key, handler)`
registers any virtual key and the handler receives the `KeyDispatch`, so a later
key can broadcast a command to every instance (`broadcast`) or address one tile
(`unicast`). Standard library only: ctypes against user32, no dependency.

Two Win32 facts the code depends on:
  * the callback runs on the thread that installed the hook, and only while that
    thread pumps messages — so the hook owns a pump thread of its own, installed
    before the first tile launches;
  * the hook sees input before any window does, and a **nonzero** return from the
    callback suppresses the event. Only bound keys are suppressed; everything else
    is handed to `CallNextHookEx`, whose 0 lets the key reach the focused window.
    Returning this backwards is the classic hook bug: bound keys leak to mpv while
    every other keystroke on the machine goes dead.

Stopping a tile is not done by killing its process: the handler sends mpv a
`quit` command over the tile's IPC pipe (§11c), and only falls back to
terminating the process if the pipe is unavailable or the player did not exit.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

from src.mpv_ipc import QUIT_COMMAND, seek_command

WH_KEYBOARD_LL = 13
PM_REMOVE = 1
LLKHF_INJECTED = 0x10
LLKHF_UP = 0x80

VK_ESCAPE = 0x1B
VK_Q = 0x51
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
RETRY_ATTEMPTS = 3
QUIT_WAIT = 2.0
# §15 item 9: every player is gone ~5 s after Ctrl+C. stop_all runs the
# per-instance stop attempts concurrently against ONE shared deadline, so a
# tile whose pipe cannot be opened cannot stall the others; whatever is still
# alive past the deadline is terminated without further IPC waits.
STOP_DEADLINE = 3.0      # shared budget for the concurrent stop attempts
STOP_JOIN_SLACK = 1.0    # past the deadline: let one in-flight IPC call end
STOP_FINAL_WAIT = 0.5    # past the deadline: reap the terminated survivors
STOP_WORKER_JOIN = 2.0   # close_ipc: wait out a stop worker still inside an
                         # IPC send before closing its pipe
STOP_JOIN_SLICE = 0.05   # cancellation-aware joins poll the cancel predicate
                         # this often instead of blocking for the whole join

user32 = ctypes.windll.user32
# The callback and CallNextHookEx both return the pointer-sized LRESULT.
_HookProc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM,
                               ctypes.c_void_p)

user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HookProc, wintypes.HINSTANCE, wintypes.DWORD]
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM,
                                  ctypes.c_void_p]


class KeyEvent:
    """One key event as the hook saw it."""
    __slots__ = ("key", "down", "injected")

    def __init__(self, key: int, down: bool, injected: bool = False):
        self.key = key
        self.down = down
        self.injected = injected

    def __repr__(self) -> str:
        return f"KeyEvent({self.key:#04x}, down={self.down}, injected={self.injected})"


class Instance:
    """A tile the dispatch layer can address.

    `handle` is the process the renderer launched, `terminate` that renderer's
    shutdown callable, `cleanup` an optional post-exit cleanup callable, `ipc`
    the tile's IPC client (None for stubs), `id` the tile identity used for
    unicast, and `seekable` whether the LEFT/RIGHT keys (§12e) step this tile's
    play position - set from the renderer's `seekable` contract attribute, so
    slideshow tiles are skipped.
    """
    __slots__ = ("id", "handle", "terminate", "label", "ipc", "cleanup", "seekable", "rect")

    def __init__(self, id, handle, terminate, label: str = "", ipc=None, cleanup=None,
                 seekable: bool = False, rect=None):
        self.id = id
        self.handle = handle
        self.terminate = terminate
        self.label = label
        self.ipc = ipc
        self.cleanup = cleanup
        self.seekable = seekable
        # The tile's screen rect (src.media.Rect), when known: the messenger
        # uses it to find the topmost, then leftmost, live tile.
        self.rect = rect

    def alive(self) -> bool:
        """True while the process is still running.

        A handle with no `poll` (a stub without process semantics) counts as
        alive so `stop` still calls `terminate` on it.
        """
        poll = getattr(self.handle, "poll", None)
        if poll is None:
            return True
        return poll() is None


class KeyDispatch:
    """Maps virtual keys to handlers over the set of live tile instances."""

    def __init__(self, retry_attempts: int = RETRY_ATTEMPTS, quit_wait: float = QUIT_WAIT):
        self.instances = {}
        self.handlers = {}
        self.retry_attempts = max(1, retry_attempts)
        self.quit_wait = quit_wait
        # stop_all workers that outlived its joins: they may still be inside
        # an IPC send, so close_ipc waits them out before closing their pipes.
        self._stop_threads = []

    def add_instance(self, id, handle, terminate, label: str = "", ipc=None,
                     cleanup=None, seekable: bool = False, rect=None) -> Instance:
        instance = Instance(id, handle, terminate, label, ipc, cleanup, seekable, rect)
        self.instances[id] = instance
        return instance

    def remove_instance(self, id) -> None:
        self.instances.pop(id, None)

    def bind(self, key: int, handler) -> None:
        """Handle `key` with `handler(event, dispatch)`."""
        self.handlers[key] = handler

    def handle(self, event: KeyEvent) -> bool:
        """Return True when a handler consumed the key, so the hook swallows it.

        Only key-down events reach a handler, so one press fires once. A handler
        that raises is reported rather than allowed to take the run loop down.
        """
        handler = self.handlers.get(event.key)
        if handler is None or not event.down:
            return False
        try:
            handler(event, self)
        except Exception as exc:
            print(f"error: handler for key {event.key:#04x} failed: {exc}", file=sys.stderr)
        return True

    def stop(self, id) -> bool:
        """Stop one instance: ask mpv to quit, terminate it if that did not work.

        Already gone is success: another path may have closed the tile between the
        check and the call, so a missing process is not an error. Each attempt tries
        mpv's `quit` over the tile's pipe first (§11c) and falls back to the process
        handle in the *same* attempt when that attempt did not end the player — no
        reply, a reply that is not mpv's `success` (a rejected command still answers,
        with `{"error": "error"}`), or a send that raised. An accepted quit gets
        `quit_wait` seconds before terminate is called.
        """
        instance = self.instances.get(id)
        if instance is None:
            return True
        return self._stop_instance(instance, None)

    def _stop_instance(self, instance, deadline) -> bool:
        """The stop loop for one instance; `deadline` caps it (monotonic seconds).

        `None` runs the full `retry_attempts`. With a deadline, no attempt
        starts after it and every exit wait gets only the time left, so
        `stop_all` can fan the attempts out over one thread per tile without
        one tile stalling the others (§12a, §15 item 9).
        """
        last_error = None
        attempts = 0
        for _ in range(self.retry_attempts):
            if deadline is not None and time.monotonic() >= deadline:
                break
            attempts += 1
            if not instance.alive():
                self._cleanup(instance)
                return True
            asked_player = False
            try:
                reply = instance.ipc.send(QUIT_COMMAND) if instance.ipc is not None else None
                asked_player = isinstance(reply, dict) and reply.get("error") == "success"
            except Exception as exc:
                last_error = f"the quit command raised {exc}"
            if asked_player:
                last_error = "mpv accepted quit but stayed running"
                if self._wait_for_exit(instance, self._time_left(deadline, self.quit_wait)):
                    self._cleanup(instance)
                    return True
            else:
                last_error = "mpv never accepted the quit command"
            try:
                instance.terminate(instance.handle)
            except Exception as exc:
                last_error = f"terminate raised {exc}"
                continue
            last_error = "the handle was still running after terminate"
            if self._wait_for_exit(instance, self._time_left(deadline, self.quit_wait)):
                return True
        if instance.alive():
            if attempts:
                print(f"error: could not stop tile {instance.label or instance.id} after "
                      f"{attempts} attempts: {last_error}", file=sys.stderr)
            # Zero attempts means the caller's deadline had already passed when
            # the worker started; the past-deadline termination fan-out and the
            # caller's own report own that case, not this message.
            return False
        return True

    @staticmethod
    def _time_left(deadline, seconds: float) -> float:
        """`seconds`, capped at the shared deadline (monotonic seconds)."""
        if deadline is None:
            return seconds
        return max(0.0, min(seconds, deadline - time.monotonic()))

    @staticmethod
    def _cleanup(instance: Instance) -> None:
        """Run a renderer's post-exit cleanup, if it has one."""
        if instance.cleanup is None:
            return
        try:
            instance.cleanup(instance.handle)
        except Exception as exc:
            print(f"warn: cleanup for tile {instance.label or instance.id} failed: {exc}",
                  file=sys.stderr)

    @staticmethod
    def _wait_for_exit(instance: Instance, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and instance.alive():
            time.sleep(0.05)
        return not instance.alive()

    def stop_all(self, deadline=None) -> list:
        """Stop every instance concurrently; returns the labels that failed.

        One thread per instance runs the same stop loop — quit over IPC, then
        terminate — against ONE shared deadline, so six tiles whose pipes
        cannot be opened still finish inside the ~5 s shutdown target
        (spec §15 item 9). Whatever is still alive when the deadline passes is
        terminated without further IPC waits — every survivor's termination
        issued at once, each on its own thread — and then reaped within one
        shared window; the returned labels are the tiles that could not be
        stopped cleanly.

        `deadline` (monotonic seconds) anchors the attempt window; `None`
        starts it now. mode_run.py measures it from the stop request, so a press
        that lands while a relayout is retiring or a rollback is discarding
        still gets the full ~5 s target instead of whatever is left when the
        shutdown finally runs.
        """
        return [instance.label or instance.id
                for instance in self._stop_instances(list(self.instances.values()),
                                                     deadline=deadline)]

    def stop_group(self, ids, cancel=None, deadline=None) -> list:
        """Stop exactly these tile ids concurrently; returns the ids that failed.

        The same one-thread-per-tile fan-out and one shared deadline stop_all
        uses, for a subset: the SPACE relayout retires its old batch through
        this (§12d), so a tile whose pipe cannot be opened cannot stall the
        retirement behind serial retries. Ids with no instance are ignored —
        a tile may already be gone. Failed ids stay tracked in dispatch and
        the registry, so the final shutdown retries them.

        `cancel` is a predicate polled between join slices: once it returns
        true the remaining joins are abandoned and every instance still alive
        comes back as failed, handed off to the caller's next stop (the
        shutdown after a stop request) instead of being waited out here.
        """
        instances = [self.instances[i] for i in ids if i in self.instances]
        return [instance.id for instance in
                self._stop_instances(instances, deadline=deadline, cancel=cancel)]

    def _stop_instances(self, instances, deadline=None, cancel=None) -> list:
        """The concurrent stop machinery stop_all and stop_group share: one
        thread per instance against one shared deadline, the past-deadline
        termination fan-out, and one shared reap window. Returns the instances
        that could not be stopped cleanly.

        `deadline` (monotonic seconds) anchors the attempt window; `None`
        starts it now. `cancel` is a predicate polled between join slices:
        once it returns true the joins stop there and the still-alive
        instances are returned as failed - their stop workers keep running as
        daemon threads (close_ipc still waits them out before closing a pipe),
        and the caller hands them to its next stop.
        """
        if not instances:
            return []
        if deadline is None:
            deadline = time.monotonic() + STOP_DEADLINE
        threads = []
        for instance in instances:
            thread = threading.Thread(target=self._stop_instance,
                                      args=(instance, deadline),
                                      daemon=True,
                                      name=f"tyler-stop-{instance.label or instance.id}")
            threads.append(thread)
        for thread in threads:
            thread.start()
        # Every attempt clamps its waits to the deadline; only the one IPC
        # call a worker is in the middle of can run past it.
        join_until = deadline + STOP_JOIN_SLACK
        cancelled = False
        for thread in threads:
            if cancel is None:
                thread.join(timeout=max(0.0, join_until - time.monotonic()))
                continue
            # Cancellation-aware join: poll the predicate in short slices, so
            # a stop request that lands mid-group ends the wait within one
            # slice instead of holding it for the rest of the deadline.
            while thread.is_alive() and not cancel() and time.monotonic() < join_until:
                thread.join(timeout=STOP_JOIN_SLICE)
            if cancel():
                cancelled = True
                break
        # A stop worker whose attempt ran past the joins may still be inside
        # an IPC send when this returns: it owns its tile's pipe until it is
        # done, and close_ipc() waits it out before closing anything.
        self._stop_threads.extend(threads)
        if cancelled:
            # Hand-off: no termination fan-out, no reap. Every instance still
            # alive goes back to the caller as failed; the stop that follows
            # the caller's stop request retries them under its own deadline.
            return [instance for instance in instances if instance.alive()]
        # Past the deadline: issue a termination to every survivor at once.
        # terminate() waits on the player's teardown by itself (five seconds,
        # then a kill and five more); issued serially on this thread those
        # waits stack, and one stuck player would eat the whole shutdown
        # target before the next tile is even signalled.
        kill_threads = []
        for instance in instances:
            if instance.alive():
                thread = threading.Thread(target=self._terminate_quietly,
                                          args=(instance,),
                                          daemon=True,
                                          name=f"tyler-kill-{instance.label or instance.id}")
                kill_threads.append(thread)
        for thread in kill_threads:
            thread.start()
        # One shared reap window for every terminated survivor, not one per tile.
        reap_deadline = time.monotonic() + STOP_FINAL_WAIT
        failed = []
        for instance in instances:
            while instance.alive() and time.monotonic() < reap_deadline:
                time.sleep(0.05)
            if instance.alive():
                failed.append(instance)
        return failed

    @staticmethod
    def _terminate_quietly(instance: Instance) -> None:
        """Issue one survivor's termination off the main thread.

        A failure here is not raised: the reap loop reports the tile as
        failed, which is the same verdict a raise would produce.
        """
        try:
            instance.terminate(instance.handle)
        except Exception:
            pass

    def send(self, id, command) -> bool:
        """Send one IPC command to one tile (§11c).

        False when the tile has no pipe or mpv gave no reply — a tile that is
        already gone replies nothing, so callers check `alive()` separately.
        """
        instance = self.instances.get(id)
        if instance is None or instance.ipc is None:
            return False
        return instance.ipc.send(command) is not None

    def send_all(self, command) -> list:
        """Send one IPC command to every tile; returns the labels that got no reply."""
        return [(instance.label or instance.id)
                for instance in list(self.instances.values())
                if not self.send(instance.id, command)]

    def get_property(self, id, name: str):
        """Read one mpv property (`{"command":["get_property",name]}`).

        Returns the reply's `data` value, or None when the tile has no pipe
        or mpv gave no reply. The messenger reads `time-pos` after a seek.
        """
        instance = self.instances.get(id)
        if instance is None or instance.ipc is None:
            return None
        reply = instance.ipc.send(("get_property", name))
        if isinstance(reply, dict) and "data" in reply:
            return reply["data"]
        return None

    def seek(self, percent: float) -> list:
        """Step every seekable tile's play position by `percent` percent (§12e).

        Negative steps backward. Only tiles whose renderer declared them
        seekable are addressed: a slideshow tile cycles a playlist and has no
        single position to step through, so LEFT/RIGHT skip it entirely. Returns
        the labels of the seekable tiles that got no reply - a tile whose pipe is
        gone simply does not move, like `send` for any other command.

        The step wraps around the ends: `time-pos` and `duration` are read
        first and the target is taken modulo the duration, so LEFT at 0:05
        with a 2 % interval in a 1 h video lands at about 00:58:53, and
        RIGHT past the end wraps to the beginning. mpv's own
        `relative-percent` seek would clamp at both ends instead.
        """
        failed = []
        for instance in list(self.instances.values()):
            if not instance.seekable:
                continue
            pos = self.get_property(instance.id, "time-pos")
            total = self.get_property(instance.id, "duration")
            if pos is None or not total:
                if not self.send(instance.id, seek_command(percent)):
                    failed.append(instance.label or instance.id)
                continue
            target = (pos + percent / 100.0 * total) % total
            if not self.send(instance.id, ("seek", target, "absolute")):
                failed.append(instance.label or instance.id)
        return failed

    def close_ipc(self) -> None:
        """Release every pipe, once no stop worker can still be using one.

        stop_all() joins its workers only as far as the shared deadline
        allows; a worker still inside ipc.send() owns its tile's pipe, and
        closing the client under an overlapped call the OS has not confirmed
        finished frees buffers Windows may still write to. So wait the
        stragglers out first - on a deadline of their own, separate from the
        stop attempts' - then close. A worker that outlives even this wait is
        not lost: IpcClient serialises its own send against its close. Safe
        to call when no stop attempt ever ran.
        """
        join_until = time.monotonic() + STOP_WORKER_JOIN
        for thread in self._stop_threads:
            thread.join(timeout=max(0.0, join_until - time.monotonic()))
        self._stop_threads.clear()
        for instance in self.instances.values():
            if instance.ipc is not None:
                instance.ipc.close()

    def broadcast(self, command) -> list:
        """Apply `command(instance)` to every instance; returns the failed labels."""
        failed = []
        for instance in list(self.instances.values()):
            try:
                command(instance)
            except Exception as exc:
                failed.append(f"{instance.label or instance.id}: {exc}")
        return failed

    def unicast(self, id, command) -> bool:
        """Apply `command(instance)` to one instance; False if unknown or it fails."""
        instance = self.instances.get(id)
        if instance is None:
            return False
        try:
            command(instance)
        except Exception as exc:
            print(f"error: command to tile {instance.label or instance.id} failed: {exc}",
                  file=sys.stderr)
            return False
        return True


class KeyboardHook:
    """A WH_KEYBOARD_LL hook wired to a KeyDispatch.

    The hook and its message pump live on one dedicated thread: Win32 calls the
    callback on the thread that installed the hook, and only while that thread
    pumps messages. Installing on the run thread and pumping in the poll loop
    leaves the gap between install and the first pump unguarded, which is where a
    keystroke escapes to whatever window has focus - normally the terminal.

    `install` returns False when the system refuses the hook; the run then behaves
    exactly as before and Ctrl+C remains the way out. The exit key is an extra
    exit path, never the only one.
    """

    def __init__(self, dispatch: KeyDispatch):
        self.dispatch = dispatch
        self.handle = None
        self.callback = None
        self.installed = False
        self.handled = 0          # keys the dispatch consumed; proof the hook lives
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None

    def _callback(self, nCode, wParam, lParam):
        # Nonzero = suppress, 0 = pass on. Anything that is not a key event
        # (nCode < 0: HC_TEST, no-op codes) is forwarded untouched.
        if nCode != 0:
            return user32.CallNextHookEx(self.handle, nCode, wParam, lParam)
        try:
            # KBDLLHOOKSTRUCT: vkCode, scanCode, flags, time, extraInfo
            fields = ctypes.cast(lParam, ctypes.POINTER(ctypes.c_uint32 * 5))[0]
            flags = fields[2]
            event = KeyEvent(fields[0], not (flags & LLKHF_UP),
                             bool(flags & LLKHF_INJECTED))
            bound = fields[0] in self.dispatch.handlers
            if event.down and self.dispatch.handle(event):
                self.handled += 1
            if bound:
                # Swallowed on press *and* release: forwarding the release alone
                # still gives the focused window a half-key.
                return 1
        except Exception as exc:
            print(f"warn: keyboard hook callback failed: {exc}", file=sys.stderr)
        return user32.CallNextHookEx(self.handle, nCode, wParam, lParam)

    def _pump(self) -> None:
        self.callback = _HookProc(self._callback)
        self.handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self.callback, None, 0)
        self.installed = bool(self.handle)
        self._ready.set()
        if not self.installed:
            return
        msg = wintypes.MSG()
        while not self._stop.is_set():
            # Drain the queue so the OS can deliver key events to the callback.
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                pass
            time.sleep(0.02)
        user32.UnhookWindowsHookEx(self.handle)
        self.handle = None
        self.callback = None
        self.installed = False

    def install(self) -> bool:
        if self.installed:
            return True
        self._thread = threading.Thread(target=self._pump, daemon=True,
                                       name="tyler-keyboard-hook")
        self._thread.start()
        self._ready.wait(2.0)
        return self.installed

    def uninstall(self) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._thread = None
