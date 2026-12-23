"""One SIGINT case, executed in its own process (docs/tyler-spec.md §15).

`test_window_geometry.py` spawns this and enforces the wall-clock timeout from
the parent: the interrupt raises SIGINT **in this process**, so a run that has
already failed - and restored the previous handler - can never send the signal
into the test runner and tear the suite down. The player cleanup is the
child's own: it terminates exactly the players it traced, through their Popen
handles, in its finally. The parent spawns this child into a kill-on-close
Job Object and terminates the whole job when the wall clock runs out - killing
the child alone would strand its players, since the child never reaches its
finally.

    sigint_driver.py <seed> <config> <alive-seconds>

The case runs `run()` with the real mpv renderers, interrupts it once the tiles
have been live for `alive-seconds`, and measures two snapshots against the PIDs
the case launched - the live tiles and whatever survives the shutdown. Facts
are printed as JSON on stdout; the exit code is the program's.
"""
import ctypes
import json
import os
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/functional
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

import src.mode_run as run_mode
from src.config import load_config
from src.renderers import _mpv_base

user32 = ctypes.windll.user32
RECT = type("RECT", (ctypes.Structure,),
            {"_fields_": [("left", ctypes.c_long), ("top", ctypes.c_long),
                          ("right", ctypes.c_long), ("bottom", ctypes.c_long)]})
ENUM_CB = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
# Spec §15 item 9: Ctrl+C → all mpv processes terminate within ~5 s. The
# shutdown monitor measures from the interrupt itself - not from run()'s
# return - and fails the case when players or windows outlive this deadline.
SHUTDOWN_GRACE_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 0.1
EXIT_TIMEOUT = 5

# 64-bit handle hygiene: ctypes defaults truncate pointers to c_int, so every
# function carrying an HWND gets an explicit restype/argtype. Without these a
# 64-bit HWND is passed or returned as 32-bit and names the wrong window, or none.
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_ulong)]
user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = ctypes.c_bool


def tyler_windows():
    """Every window whose title is a tyler tile rect, with its geometry."""
    found = []

    def visit(hwnd, _):
        length = user32.GetWindowTextLengthW(hwnd)
        if length:
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if buffer.value.startswith("tyler-"):
                rect = RECT()
                user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
                found.append((hwnd, buffer.value, rect.left, rect.top,
                              rect.right - rect.left, rect.bottom - rect.top))
        return True

    user32.EnumWindows(ENUM_CB(visit), 0)
    return found


def window_pid(hwnd: int) -> int:
    """The process that owns a window (0 if the window died meanwhile)."""
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def main() -> int:
    seed = int(sys.argv[1])
    config = sys.argv[2]
    alive_seconds = float(sys.argv[3])

    spawned = []
    # The shutdown measurement: pressed = monotonic timestamp of the SIGINT,
    # gone_at = when the last player and window disappeared, missed = what
    # was still up when the deadline passed.
    stop = {"pressed": None, "gone_at": None, "missed": None}
    original_launch = _mpv_base.MpvRenderer.launch

    def traced(renderer, item, rect, cfg, tile_id):
        proc = original_launch(renderer, item, rect, cfg, tile_id)
        spawned.append(proc)
        return proc

    _mpv_base.MpvRenderer.launch = traced

    def case_windows():
        """The tiles this case launched, measured.

        The title prefix alone is not ownership: a normal tyler session
        running on the same desktop would have its tiles counted as this
        case's, so every window is checked against the PIDs this case
        launched before it is measured (the exit-key driver picks its
        target the same way).
        """
        owned = {proc.pid for proc in spawned}
        return [(title, x, y, w, h)
                for hwnd, title, x, y, w, h in tyler_windows()
                if window_pid(hwnd) in owned]

    live = []

    def interrupt():
        time.sleep(alive_seconds)
        # Capture the live tiles, then interrupt: the handler runs in this
        # process, inside run()'s own shutdown path, so a run that has
        # already exited can never send the signal into another process.
        live.extend(case_windows())
        stop["pressed"] = time.monotonic()
        signal.raise_signal(signal.SIGINT)

    def monitor_shutdown():
        """Measure the shutdown from the interrupt itself (§15 item 9).

        Starting the ~5 s clock only after run() returns would let a slow
        shutdown pass as long as it finished before the parent's timeout, so
        this observes the case's players and windows from the interrupt, in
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
            alive = sum(proc.poll() is None for proc in spawned)
            if alive == 0 and not case_windows():
                stop["gone_at"] = time.monotonic()
                return
            time.sleep(POLL_INTERVAL_SECONDS)
        stop["missed"] = {
            "alive": sum(proc.poll() is None for proc in spawned),
            "windows": len(case_windows()),
        }

    monitor = threading.Thread(target=monitor_shutdown, daemon=True)
    monitor.start()
    threading.Thread(target=interrupt, daemon=True).start()

    code = None
    after = []
    try:
        try:
            code = run_mode.run(load_config(config), False, False, seed)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        # Settle the shutdown monitor, then snapshot what run() left BEHIND,
        # before the emergency cleanup below: that cleanup terminates
        # survivors, so measuring after it would let cleanup mask what run()
        # actually did.
        monitor.join(timeout=SHUTDOWN_GRACE_SECONDS + 1)
        after = case_windows()
    finally:
        # Only the players this case started; a still-running one is
        # terminated. Never reached with mpv windows left: run()'s own
        # shutdown is measured above, and this is the last resort.
        for proc in spawned:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=EXIT_TIMEOUT)
                except Exception:
                    proc.kill()

    pressed = stop["pressed"]
    on_time = None if pressed is None else stop["gone_at"] is not None
    print("REPORT " + json.dumps({
        "code": code,
        "windows_live": live,
        "windows_after": after,
        "spawned": [proc.pid for proc in spawned],
        "shutdown_on_time": on_time,
        "shutdown_seconds": (round(stop["gone_at"] - pressed, 2)
                             if on_time else None),
        "shutdown_missed": stop["missed"],
    }))
    # A shutdown that misses the deadline fails the case even when every
    # window eventually closes: the clock starts at the interrupt itself
    # (§15 item 9), not at run()'s return.
    return 1 if on_time is False else code


if __name__ == "__main__":
    sys.exit(main())