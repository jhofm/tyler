"""One interactive tile case, executed in its own process (docs/tyler-spec.md §15).

`test_exit_key.py` spawns this and enforces the wall-clock timeout from the parent:
if the hook never sees the stop key, `run()` stays in its launch loop and a
`thread.join(timeout=…)` in the same process is never reached. The parent owns
this child and every player it launches in a kill-on-close Job Object, assigned
before this child's first instruction runs, so when the wall clock runs out the
parent terminates the job - exactly these processes, never a recycled PID.

    tile_driver.py <case> <seed> <config>

Facts about the case are printed as JSON on stdout; the exit code is the program's.
"""
import argparse
import ctypes
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/functional
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

import src.mode_run as run_mode
from src.config import load_config
from src.exit_hook import KeyDispatch, KeyboardHook, VK_LEFT, VK_RIGHT
from src.mpv_ipc import IpcClient, PIPE_PREFIX, REPLY_TIMEOUT, ipc_pipe
from src.renderers import _mpv_base

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
ENUM_CB = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
VK_Q = 0x51
VK_F15 = 0x8F
VK_P = 0x50          # mpv's own pause toggle; tyler does not bind it
VK_SPACE = 0x20      # §12d: the relayout key
TILES = 3
LAUNCH_TIMEOUT = 25
EXIT_TIMEOUT = 5
FOREGROUND_TIMEOUT = 3
WINDOW_TIMEOUT = 10
# Upper bound on waiting for a SPACE relayout to finish (new tiles up AND the old
# ones retired). A healthy relayout takes a few seconds; this only bounds a stuck
# one so the case cannot hang the suite.
RELAYOUT_TIMEOUT = 30
# Upper bound on waiting for a LEFT/RIGHT press to move a tile (§12e): the
# poll loop drains at most one POLL_SECONDS (1 s) late, so this only bounds a
# wedged pipe - the case cannot hang the suite on a seek that never lands.
SEEK_TIMEOUT = 6
SEEK_SETTLE = 0.4        # grace after pausing and seeding a tile's position
# Spec §15 item 9: everything is gone within ~5 s of the stop press. The
# shutdown monitor measures from the press itself - not from run()'s return -
# and fails the case when players or windows outlive this deadline.
SHUTDOWN_GRACE_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 0.1
WS_VISIBLE = 0x10000000
SW_SHOW = 5

# 64-bit handle hygiene: ctypes defaults truncate pointers to c_int, so every
# function carrying an HWND gets an explicit restype/argtype. Without these a
# 64-bit HWND is passed or returned as 32-bit and names the wrong window, or none.
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_ulong)]
user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
user32.IsWindowVisible.restype = ctypes.c_bool
user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ulong,
                               ctypes.c_void_p]
user32.CreateWindowExW.argtypes = [ctypes.c_ulong, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                   ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
user32.CreateWindowExW.restype = ctypes.c_void_p
# focus_target's forcing recipe borrows the foreground thread's input rights
# and reads its own thread id; both quantities are 32-bit, declared to match
# the handle hygiene above.
user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
user32.AttachThreadInput.restype = ctypes.c_bool
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = ctypes.c_ulong


def tyler_windows():
    """Every visible window whose title names a tyler tile."""
    found = []

    def visit(hwnd, arg):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value.startswith("tyler-"):
                    found.append((hwnd, buffer.value))
        return True

    user32.EnumWindows(ENUM_CB(visit), 0)
    return found


def window_pid(hwnd: int) -> int:
    """The process that owns a window (0 if the window died in the meantime)."""
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_rect(hwnd):
    """The (x, y, w, h) of a window, or None if its rect cannot be read.

    §12d: relayout replacements launch at the off-screen staging corner, so
    a window that never got moved onto its rect would be invisible - this
    measurement is what proves the reveal move happened.
    """
    rect = run_mode._RECT()
    if not run_mode._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


class FocusError(RuntimeError):
    """The target window never held the foreground; the press was refused."""


def focus_target(hwnd: int) -> None:
    """Bring a window to the foreground and verify it actually got there.

    SetForegroundWindow is asynchronous: poll GetForegroundWindow until it
    matches. It is also silently refused from a process without foreground
    permission - the same veto family as SetWindowPos(HWND_TOP) over the
    foreground window (src/mode_run.py's set_window_zorder) - and those rights
    follow the last input: a suite running while someone works in another
    window had no chance with the plain call, which was the focus_error
    flakiness. So after a brief grace for the plain call (the common path -
    target already foreground, or the call simply takes a few polls - never
    pays for the recipe), the poll escalates:

      * AttachThreadInput onto the foreground thread's input queue around
        the call, borrowing its rights, then detach;
      * if that still does not take, an inert VK_F15 press to register user
        input for this process, so the next round also carries rights of its
        own behind the borrow.

    Raises FocusError if none of that ever puts the target in the
    foreground - keybd_event writes into the system keyboard stream, so a
    key injected without the target focused would land in whatever window
    happens to hold it instead.
    """
    user32.SetForegroundWindow(hwnd)
    deadline = time.time() + FOREGROUND_TIMEOUT
    grace = time.time() + 0.5
    while user32.GetForegroundWindow() != hwnd:
        if time.time() >= deadline:
            raise FocusError(f"foreground never became window {hwnd} within "
                             f"{FOREGROUND_TIMEOUT}s (still "
                             f"{user32.GetForegroundWindow()!r})")
        if time.time() >= grace:
            fg = user32.GetForegroundWindow()
            fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
            my_tid = kernel32.GetCurrentThreadId()
            attached = False
            if fg_tid and fg_tid != my_tid:
                attached = bool(user32.AttachThreadInput(my_tid, fg_tid, True))
            user32.SetForegroundWindow(hwnd)
            if attached:
                user32.AttachThreadInput(my_tid, fg_tid, False)
            if user32.GetForegroundWindow() != hwnd:
                user32.keybd_event(VK_F15, 0, 0, 0)
                user32.keybd_event(VK_F15, 0, 2, 0)
        time.sleep(0.05)


def inject(vk: int) -> None:
    """One key press, through the same path a physical keyboard uses.

    The caller must have verified the target holds the foreground first
    (focus_target), or be pressing the exit key, which the global hook sees
    from any window.
    """
    user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.05)
    user32.keybd_event(vk, 0, 2, 0)


def scratch_window():
    """A tiny static window the case owns, used as the keystroke target.

    Created visible: an invisible window can never hold the foreground, and a
    press aimed at one would be blind.
    """
    hwnd = user32.CreateWindowExW(0, "Static", "not-a-tile",
                                  0x1000000 | 0x4000000 | WS_VISIBLE,
                                  100, 100, 120, 60,
                                  None, None, None, None)
    user32.ShowWindow(hwnd, SW_SHOW)
    return hwnd


class UnreachableIpc:
    """Stand-in for a pipe that never opens, to exercise the terminate fallback."""

    def __init__(self, pipe):
        self.pipe = pipe

    def connect(self, **kwargs):
        return False

    def send(self, command):
        return None

    def close(self):
        pass


def pause_flags(pipes):
    """`pause` for every tile, read over its IPC pipe (None if the pipe is closed)."""
    flags = []
    for pipe in pipes:
        client = IpcClient(pipe)
        if not client.connect(attempts=3):
            flags.append(None)
            continue
        reply = client.send(("get_property", "pause"), timeout=1.0)
        client.close()
        flags.append(reply.get("data") if reply else None)
    return flags


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("case")
    parser.add_argument("seed", type=int)
    parser.add_argument("config")
    args = parser.parse_args()

    spawned, pipes = [], []
    launches = []            # (rect, item.path, item.renderer) per tile, launch order
    facts = {"paused": [], "presses": 0, "alive_after_unbound": None,
             "focus_error": None, "relayout": None, "seek": None}
    # The shutdown measurement: pressed = monotonic timestamp of the stop
    # press, gone_at = when the last player and window disappeared,
    # missed = what was still up when the deadline passed.
    stop = {"pressed": None, "gone_at": None, "missed": None}
    probe_hook = None

    original_launch = _mpv_base.MpvRenderer.launch

    def traced(renderer, item, rect, cfg, tile_id, **kwargs):
        # `staged` (§12d) is a relayout-only keyword: the window launches at
        # the off-screen corner, but the recorded rect stays the real one -
        # the launch fingerprint compares layouts, not staging.
        proc = original_launch(renderer, item, rect, cfg, tile_id, **kwargs)
        spawned.append(proc)
        pipes.append(ipc_pipe(tile_id))
        launches.append((rect, item.path, item.renderer))
        return proc

    _mpv_base.MpvRenderer.launch = traced

    # Every command written to a pipe is recorded with its pipe, so the seek
    # case can prove which tiles were addressed (§12e). This also logs the
    # driver's own probes; the case filters for the relative-percent seeks
    # tyler sends, not the absolute-percent seed it sends itself.
    send_log = []
    original_send = IpcClient.send

    def traced_send(self, command, timeout=REPLY_TIMEOUT):
        reply = original_send(self, command, timeout)
        send_log.append((self.pipe, tuple(command)))
        return reply

    IpcClient.send = traced_send

    if args.case == "no_pipe":
        _mpv_base.MpvRenderer.ipc = lambda self, tile_id: UnreachableIpc(
            ipc_pipe(tile_id))

    if args.case == "bound":
        probe = KeyDispatch()
        probe.bind(VK_P, lambda event, dispatch: facts.__setitem__("presses",
                                                            facts["presses"] + 1))
        probe_hook = KeyboardHook(probe)
        probe_hook.install()

    def wait_for_tiles(count=TILES):
        deadline = time.time() + LAUNCH_TIMEOUT
        while time.time() < deadline and len(spawned) < count:
            time.sleep(0.5)
        return len(spawned) >= count

    def wait_for_case_window(deadline):
        """First visible tyler window owned by a process this case launched.

        wait_for_tiles counts launched processes, not windows: mpv needs more
        time to create its window, and a tile of another tyler run must never
        be the press target. None if no such window appears in time.
        """
        pids = {p.pid for p in spawned}
        while time.time() < deadline:
            for hwnd, _title in tyler_windows():
                if window_pid(hwnd) in pids:
                    return hwnd
            time.sleep(0.25)
        return None

    def pipe_key(pipe):
        """Bare pipe name: `ipc_pipe()` returns one, `IpcClient` prepends the
        `\\\\.\\pipe\\` namespace prefix, so both sides must be reduced to the
        bare name before they are compared."""
        return pipe[len(PIPE_PREFIX):] if pipe.startswith(PIPE_PREFIX) else pipe

    def act_seek():
        """LEFT/RIGHT seek case (§12e).

        Every tile is paused and the video tiles seeded at 50 %, then LEFT and
        RIGHT are pressed through the hook and the positions the tiles actually
        report afterwards are measured: video tiles must step ~10 % of their
        duration per press, and the seek commands must have gone to video
        pipes only - a slideshow tile is never addressed. The hook is global,
        so the presses need no focused window.
        """
        if not wait_for_tiles():
            return
        video, slides = [], []
        for (_rect, _path, renderer), pipe in zip(launches, pipes):
            (video if renderer == "mpv-video" else slides).append(pipe)

        def position(pipe):
            client = IpcClient(pipe)
            if not client.connect(attempts=3):
                return None
            try:
                reply = client.send(("get_property", "percent-pos"), timeout=1.0)
                return reply.get("data") if reply else None
            finally:
                client.close()

        # Pause everything and seed the video tiles at a known position, so
        # the measured step is the press alone - not playback drift. The pipe
        # accepts a second client while tyler's own is open (measured), and
        # tyler's lazy client connects after this.
        for pipe in video + slides:
            client = IpcClient(pipe)
            if client.connect(attempts=3):
                client.send(("set_property", "pause", True), timeout=1.0)
                client.close()
        for pipe in video:
            client = IpcClient(pipe)
            if client.connect(attempts=3):
                client.send(("seek", 50, "absolute-percent"), timeout=1.0)
                client.close()
        time.sleep(SEEK_SETTLE)
        before = [position(p) for p in video]
        slides_before = [position(p) for p in slides]

        def press_and_wait(vk, previous):
            """Inject `vk`, wait until every video tile moved, report positions."""
            inject(vk)
            deadline = time.time() + SEEK_TIMEOUT
            while time.time() < deadline:
                now = [position(p) for p in video]
                if all(n is not None and o is not None and abs(n - o) > 0.5
                       for n, o in zip(now, previous)):
                    return now
                time.sleep(0.1)
            return [position(p) for p in video]

        after_left = press_and_wait(VK_LEFT, before)
        after_right = press_and_wait(VK_RIGHT, after_left)
        facts["seek"] = {
            "video_count": len(video),
            "slide_count": len(slides),
            "before": before,
            "after_left": after_left,
            "after_right": after_right,
            "slides_before": slides_before,
            "slides_after": [position(p) for p in slides],
            "video_pipes": sorted(pipe_key(p) for p in video),
            "seek_pipes": sorted({pipe_key(pipe) for pipe, cmd in send_log
                                  if cmd[0] == "seek"
                                  and cmd[2] in {"absolute", "relative-percent"}}),
        }
        stop["pressed"] = time.monotonic()
        inject(VK_Q)

    def act_space():
        """SPACE relayout case (§12d).

        Press SPACE once the first tiles are up, wait for the relayout to finish
        (fresh tiles launched AND the initial ones retired), record which tiles
        were replaced, then press Q to stop the run. The hook is global, so the
        presses do not need a focused window.
        """
        if not wait_for_tiles():
            return
        initial = list(spawned)
        inject(VK_SPACE)
        # The relayout launches new tiles while the old ones are still up and
        # retires the old ones afterwards, so it is done once new processes exist
        # AND every initial process has exited.
        deadline = time.time() + RELAYOUT_TIMEOUT
        while time.time() < deadline:
            if (len(spawned) > len(initial)
                    and all(p.poll() is not None for p in initial)):
                break
            time.sleep(0.2)
        time.sleep(0.5)  # let the new tiles' windows settle
        relayout = spawned[len(initial):]
        # §12d: every replacement window must actually sit on its rect - the
        # tiles launch at the off-screen staging corner, so a window that was
        # never moved onto its rect would be invisible, and no other recorded
        # fact here would notice.
        rect_errors = []
        for (rect, _path, _renderer), proc in zip(launches[len(initial):], relayout):
            hwnd = run_mode.find_window_by_pid(proc.pid)
            got = window_rect(hwnd) if hwnd else None
            want = (rect.x, rect.y, rect.w, rect.h)
            if got != want:
                rect_errors.append(f"pid {proc.pid}: window at {got}, rect at {want}")

        def batch_pairs(batch):
            """Sorted (x, y, w, h, media path) pairs - the same fingerprint the
            relayout search itself compares (run.layout_signature, §12d). Two
            batches with equal sorted pairs are the same media in the same
            rects, whatever the process and pipe counts say."""
            return sorted([r.x, r.y, r.w, r.h, path] for r, path, _ in batch)

        facts["relayout"] = {
            "initial_count": len(initial),
            "spawned_total": len(spawned),
            "initial_dead": all(p.poll() is not None for p in initial),
            "relayout_count": len(relayout),
            "relayout_alive": sum(p.poll() is None for p in relayout),
            # Every tile - initial or relayout - launches under a freshly drawn
            # registry id, so pipe names can never collide even at a shared rect
            # origin. A duplicate name here means the id plumbing leaked.
            "distinct_pipes": len(set(pipes)) == len(pipes),
            "initial_pairs": batch_pairs(launches[:len(initial)]),
            "relayout_pairs": batch_pairs(launches[len(initial):]),
            "window_rect_errors": rect_errors,
        }
        stop["pressed"] = time.monotonic()
        inject(VK_Q)

    def act_space_stop():
        """SPACE, then Q while the relayout is still in flight (§12d, §12a).

        A stop request during a relayout must end it without waiting it out:
        both batches - the old tiles and whatever the relayout launched -
        stay registered and go through the normal shutdown, so every player
        is gone within the monitor's ~5 s deadline measured from the press.
        """
        if not wait_for_tiles():
            return
        initial = list(spawned)
        inject(VK_SPACE)
        # Press Q the moment the relayout starts launching: it is then
        # mid-flight, which is the path this case exists for.
        deadline = time.time() + RELAYOUT_TIMEOUT
        while time.time() < deadline and len(spawned) == len(initial):
            time.sleep(0.05)
        in_flight = len(spawned) > len(initial)
        stop["pressed"] = time.monotonic()
        inject(VK_Q)
        facts["relayout"] = {
            "initial_count": len(initial),
            "spawned_total": len(spawned),
            "in_flight_at_press": in_flight,
        }

    def act():
        if args.case == "space":
            act_space()
            return
        if args.case == "seek":
            act_seek()
            return
        if args.case == "space_stop":
            act_space_stop()
            return
        if not wait_for_tiles():
            return
        # The `p` cases must press on a tile window for the key to reach mpv;
        # the rest press on the case's own scratch window. wait_for_tiles only
        # counts launched processes - mpv needs time to create its window - so
        # the window gets its own grace period after the launches.
        if args.case in ("focused", "unbound", "bound"):
            target = wait_for_case_window(time.time() + WINDOW_TIMEOUT)
            if target is None:
                facts["focus_error"] = (
                    "no visible tyler window from this case's players within "
                    f"{WINDOW_TIMEOUT}s of launch")
        else:
            target = scratch_window()

        focused = False
        if target is not None:
            try:
                focus_target(target)
                focused = True
            except FocusError as exc:
                facts["focus_error"] = str(exc)
        if focused:
            if args.case == "idle":
                inject(VK_F15)
                time.sleep(0.5)
                facts["alive_after_unbound"] = sum(p.poll() is None for p in spawned)
            elif args.case in ("unbound", "bound"):
                inject(VK_P)
                time.sleep(0.6)
                # Unfiltered: False means mpv confirmed not paused, None means the
                # IPC read failed. Dropping either would let every read fail and
                # the case still report a pause verdict.
                facts["paused"] = pause_flags(pipes)
        if focused:
            stop["pressed"] = time.monotonic()
            inject(VK_Q)
        else:
            import signal

            stop["pressed"] = time.monotonic()
            signal.raise_signal(signal.SIGINT)

    def case_windows():
        """The windows this case launched, owned by its own PIDs."""
        pids = {p.pid for p in spawned}
        return [(hwnd, title) for hwnd, title in tyler_windows()
                if window_pid(hwnd) in pids]

    def monitor_shutdown():
        """Measure the shutdown from the stop press itself (§15 item 9).

        Starting the ~5 s clock only after run() returns would let a slow
        shutdown pass as long as it finished before the parent's timeout, so
        this observes the case's players and windows from the press, in
        parallel with run()'s shutdown, and records the verdict before the
        emergency cleanup can terminate survivors. One poll interval of slack
        absorbs the observation granularity: a disappearance one poll before
        the deadline is first observable one poll after it.
        """
        while stop["pressed"] is None:
            time.sleep(POLL_INTERVAL_SECONDS)
        deadline = (stop["pressed"] + SHUTDOWN_GRACE_SECONDS
                    + POLL_INTERVAL_SECONDS)
        while time.monotonic() < deadline:
            alive = sum(p.poll() is None for p in spawned)
            if alive == 0 and not case_windows():
                stop["gone_at"] = time.monotonic()
                return
            time.sleep(POLL_INTERVAL_SECONDS)
        stop["missed"] = {
            "alive": sum(p.poll() is None for p in spawned),
            "windows": len(case_windows()),
        }

    monitor = threading.Thread(target=monitor_shutdown, daemon=True)
    monitor.start()
    thread = threading.Thread(target=act, daemon=True)
    thread.start()
    code = None
    snapshot = None
    try:
        code = run_mode.run(load_config(args.config), False, False, args.seed)
        # Settle the act thread first: it owns the recorded facts (paused,
        # presses, focus_error), and the report must carry its verdict.
        thread.join(timeout=LAUNCH_TIMEOUT + 2)
        # Settle the shutdown monitor, then snapshot what run() left BEHIND,
        # before the emergency cleanup below: that cleanup terminates
        # survivors, so measuring after it would let cleanup mask what run()
        # actually did - a tile run() failed to stop would report cleanup's
        # exit code, not run()'s.
        monitor.join(timeout=SHUTDOWN_GRACE_SECONDS + 1)
        windows = case_windows()
        snapshot = {
            "returncodes": [p.poll() for p in spawned],
            "windows_after": [title for _, title in windows],
        }
    finally:
        thread.join(timeout=LAUNCH_TIMEOUT + 2)
        if probe_hook is not None:
            probe_hook.uninstall()
        # Only the players this case started; a still-running one is terminated.
        for proc in spawned:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=EXIT_TIMEOUT)
                except Exception:
                    proc.kill()

    pressed = stop["pressed"]
    on_time = None if pressed is None else stop["gone_at"] is not None
    if snapshot is not None:
        print("REPORT " + json.dumps({
            "code": code,
            "spawned": [{"pid": p.pid, "returncode": rc}
                        for p, rc in zip(spawned, snapshot["returncodes"])],
            "windows_after": snapshot["windows_after"],
            "paused": facts["paused"],
            "presses": facts["presses"],
            "alive_after_unbound": facts["alive_after_unbound"],
            "focus_error": facts["focus_error"],
            "relayout": facts["relayout"],
            "seek": facts["seek"],
            "shutdown_on_time": on_time,
            "shutdown_seconds": (round(stop["gone_at"] - pressed, 2)
                                 if on_time else None),
            "shutdown_missed": stop["missed"],
        }))
    # A case that never verified its foreground proved nothing: fail loudly,
    # with the reason recorded in the report the parent prints on failure.
    # So does a shutdown that missed the deadline measured from the press:
    # everything must be gone within ~5 s of it (§15 item 9), however long
    # run() itself took to get there.
    return 1 if facts["focus_error"] or on_time is False else 0


if __name__ == "__main__":
    sys.exit(main())
