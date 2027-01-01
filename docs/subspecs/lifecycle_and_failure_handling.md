## 12. Lifecycle & failure handling

After launching all tiles:

- Launching is interruptible too: `stop_requested` is checked before every tile is launched, so ESC/Q/`Ctrl+C` during startup stops the tiles already up and launches nothing further (`run` returns 0).
- Loop: `proc.poll()` on every child, once per second.
- A child that exits on its own is a **failure**, unless a stop request has already
  been seen:
  1. check `stop_requested` before counting, reporting a failure budget, or committing
     to a replacement; shutdown takes precedence over recovery.
  2. `failures += 1`
  3. if `failures == 100` → print a message and exit 5 (checked after stop precedence,
     so a run whose tiles keep dying reports the budget rather than looping forever).
  4. pick the highest-weight item in the unused pool and launch it in the **same rect**;
     while unused items remain, the dead item is not reused. The tile record's process
     handle is replaced by the new one, so the next poll, the playlist cleanup and
     `shutdown()` act on the process that is actually running — not on the handle of
     the tile that died.
  5. if the unused pool is empty — a repeated tileset (§10.4) has every pool item on
     screen — the pool is replenished and the highest-weight item is drawn from it
     again, so the dead tile's own media may return; only the 100-failure budget
     (step 3) ends the run.
- `Ctrl+C` (SIGINT) → shutdown as in §12b, then exit 0.
- `ESC` or `Q` anywhere → the same shutdown (§12a). No other signal handling is
  specified in V1.

### 12a. The exit key: ESC or Q, stopping the tiles without touching the terminal

The mpv windows cover the work area and hold focus, so the terminal tyler was
started from is unreachable until the user clicks back to it. `run` therefore also
installs a global low-level keyboard hook (`WH_KEYBOARD_LL`, `src/exit_hook.py`)
that maps **ESC** and **Q** to "stop every tile", from any window, with no GUI of
its own. A third binding, **SPACE**, reshuffles the tileset instead of stopping it
(§12d), and **LEFT**/**RIGHT** step the video tiles' play position instead
(§12e).

Two keys, not one: a terminal host that intercepts ESC for its own purposes (an
agent harness, vim, a readline shell) consumes the press before tyler's hook can
act on it, so ESC is unusable there. `Q` — the key mpv itself uses to quit —
reaches tyler in every host, and it is the key the test suite injects: an
injected ESC aborts the session running the suite. Both keys bind to the same
handler.

- The hook is a dispatch layer, not an ESC special case: `bind(vk, handler)`
  registers any virtual key, and the handler receives the `KeyDispatch`, which can
  address one tile (`unicast`/`send`) or all of them (`broadcast`/`send_all`).
- Only key-down fires a handler. A low-level hook suppresses an event by returning
  **nonzero**, so a bound key returns 1 on both its press and its release (forwarding
  the release alone would still hand the focused window a half-key), and every other
  event is passed to `CallNextHookEx`, whose 0 lets the keystroke reach the app. The
  reversed version is the common hook bug: bound keys leak to mpv while ordinary
  typing is dead for the duration of the run.
- The callback runs on the thread that installed it, so the poll loop calls
  `hook.pump()` instead of sleeping outright; without pumping, no key is delivered.
- If `SetWindowsHookExW` fails, tyler warns and continues: ESC is an extra exit
  path, never the only one. `Ctrl+C` keeps working regardless.
- ESC does **not** exit the process by itself: it sets the stop flag, the loop
  exits, the hook is uninstalled and `shutdown()` runs, then `run` returns 0.
- Startup and relaunch share one cleanup guard. `Ctrl+C` is installed before the
  first tile launch, so a signal during registration stops the tiles already
  tracked instead of escaping through `KeyboardInterrupt`. The handler only raises
  the stop flag: it never shuts down from inside the signal, so a launch in flight
  is registered before `shutdown()` runs, and a second `Ctrl+C` cannot interrupt a
  cleanup that has already started. `run` restores the previous SIGINT handler in
  `finally`, so an in-process caller keeps its own Ctrl+C behaviour afterwards.
  Each launched child is registered with `KeyDispatch` before its IPC client is
  created, and a launch that raises after `Popen` has produced a child terminates
  that child before the exception reaches the guard. Every instance is also tracked
  in a `TileRegistry` (`src/tiles.py`) keyed by a fresh pseudorandom id drawn
  before `Popen` — the single source of truth for the instance's process, window
  handle, IPC client and lifecycle state (§12d), and the id names its IPC pipe and
  playlist file (§12b).

### 12b. Stopping a tile: IPC first, terminate second

A tile is stopped by asking mpv to quit rather than by killing its process. Every
tile is launched with `--input-ipc-server=<pipe>` (§13.1), where `<pipe>` is
`tyler-<tyler pid>-<tile id>` — the tile's registry id (`src/tiles.py`), a fresh
pseudorandom string drawn per spawn, qualified by the tyler pid so two runs on one
monitor never share a pipe. The pipe is opened lazily (first command), so a run
that is never interrupted opens nothing.

`stop(tile)` in `KeyDispatch`:

1. already gone → success, no error. A tile stopped by another path between the
   check and the call is not a failure (concurrent stop attempts).
2. write `{"command":["quit"],"request_id":n}` to the pipe; mpv replies on the same
   pipe, intermixed with its own `{"event":...}` lines, so the reply is matched by
   `request_id`. Reads are overlapped with a deadline, so a wedged player cannot
   stall the handler. Two Win32 details are load-bearing: the `OVERLAPPED` handed to
   `ReadFile`/`WriteFile` is the full winbase.h layout (`Internal`, `InternalHigh`,
   `Offset`/`OffsetHigh`, `hEvent`), and a timed-out call is cancelled and confirmed
   finished before its buffer is released. Measured on this machine: a struct missing
   the first two fields is 16 bytes instead of 32, so kernel32 writes the completion
   count into memory before the object and reads `hEvent` 8 bytes past it — the event
   is never signalled and every request that has to wait burns the full deadline and
   returns nothing (`get_property` on a live tile: 1.001 s timeout with the truncated
   struct, 0.044 s with the correct one). Every overlapped call carries **its own**
   event: a signal from an abandoned operation can never wake the wait of a later one.
   The call is cancelled with `CancelIoEx` (the specific operation) when kernel32
   exports it, and with `CancelIo` on the handle otherwise — one call is in flight per
   client at a time, so both cancel the same thing — and the cancellation's completion
   arrives on that operation's event (`GetOverlappedResult` then reports
   `ERROR_OPERATION_ABORTED`, and the handle still takes a new operation afterwards).
   A read that instead completes with `ERROR_BROKEN_PIPE` — the peer exited
   mid-operation — is a completion too and settles the same way; any other
   `GetOverlappedResult` failure is a failure to *query* the operation, not a
   completion, and leaves it unsettled.
   If that confirmation cannot be obtained, the operation's buffer, its `OVERLAPPED`
   and its event stay referenced for the life of the process — closing the pipe does
   not release them — and the connection is refused for reuse: `connect()` returns
   `False` while an unconfirmed operation is outstanding, because a read completing
   late would consume the next request's reply and a late write would interleave with
   the next command; `close()` stays responsible for detaching the operation and
   closing the handle. `unit.test_mpv_ipc.TestOverlappedIo` checks all
   of this against a scratch named pipe, without mpv.
3. "accepted" means the reply's `error` field is `success`. Measured: mpv quit over
   IPC exits 0; `proc.terminate()` exits 1 — the difference is what the functional
   suite uses to tell the two paths apart.
4. the same attempt falls back to `renderer.terminate(proc)` when the player is still
   running: no reply, a reply that is not `success` (mpv answers a rejected command
   with `{"error": "error"}`, which is truthy but proves nothing), or a send that
   raised. A truthy reply used to short-circuit the fallback on every retry, so a
   tile that refused to quit was never terminated.
5. retry the whole attempt up to 3 times; if the tile is still alive after the last
   attempt, report it (`warn: tiles still running after shutdown: …`) and return.

### 12c. `--dry-run`

`--dry-run` prints the layout summary, then one line per tile and the full command line it would launch. For a slideshow whose positional slide list would exceed the Windows command-line limit, that line uses `--playlist=<generated playlist path>`; `--dry-run` does not create the playlist file, launches nothing, and exits 0:

Actual output on the development machine (`py tyler.py run --config tests/test.yml --dry-run --seed 42 --tile-min 6 --tile-max 6`), where the fixture config gives `mpv-video` the videos and `mpv-slideshow` the images:

```
warn: mpv-slideshow needs at least 2 image(s) per slideshow, this ratio group has 1: C:\workspace\tyler\tests\testmedia\720x1280_f.png
warn: mpv-slideshow needs at least 2 image(s) per slideshow, this ratio group has 1: C:\workspace\tyler\tests\testmedia\1900x1000_l.png
warn: mpv-slideshow needs at least 2 image(s) per slideshow, this ratio group has 1: C:\workspace\tyler\tests\testmedia\2560x1080_e.png
layout pack  coverage 96.4%  tiles 6  min side 216  max ratio deviation 0.09%
tile 1: 2482x1392+0+0   1.78 letterbox   C:\workspace\tyler\tests\testmedia\1919x1076_k.png   [slideshow of 2 slides]
  ~\Downloads\mpv\mpv.exe --no-config --terminal=no --msg-level=all=error --osc=no --cursor-autohide=always --border=no --title-bar=no --window-corners=donotround --show-in-taskbar=no --mute=yes --geometry=2482x1392+0+0 --title=tyler-0x0 --input-ipc-server=tyler-<pid>-<id> --loop-playlist=inf --image-display-duration=0.5 C:\workspace\tyler\tests\testmedia\1919x1076_k.png C:\workspace\tyler\tests\testmedia\sub\640x360_h.png
tile 2: 742x417+2482+0   16:9 letterbox   C:\workspace\tyler\tests\testmedia\640x360_v.mp4
  ~\Downloads\mpv\mpv.exe --no-config --terminal=no --msg-level=all=error --osc=no --cursor-autohide=always --border=no --title-bar=no --window-corners=donotround --show-in-taskbar=no --mute=yes --geometry=742x417+2482+0 --title=tyler-2482x0 --input-ipc-server=tyler-<pid>-<id> --loop-file=inf --image-display-duration=inf --start=37% C:\workspace\tyler\tests\testmedia\640x360_v.mp4
```

The command line is serialized with `subprocess.list2cmdline` — the exact rule `Popen` uses — so an argument containing a space is printed quoted and stays one argument. A plain whitespace join would print a line that launches a different tile for any path with a space (`tests/functional/test_slideshow_cli.py`).

`coverage`, `min side` and `max ratio deviation` are computed by the core from the rects the layout plugin returned, so a geometry regression is visible in the output without parsing the rects. A rect is `exact` when `rect.w * item.height == rect.h * item.width` (§10.6), otherwise `letterbox`.

`--dry-run` still validates config, builds the pool, and runs the layout — it is the acceptance test for the geometry.

### 12d. The relayout key: SPACE, reshuffling the tileset in place

**SPACE** is bound to a second handler on the same dispatch (§12a). Pressing it
replaces the running tileset with a freshly sampled layout without stopping the
run. Binding it also means SPACE no longer reaches mpv, so it stops toggling mpv's
own pause — an expected consequence of intercepting the key.

- The handler runs on the hook's pump thread and only raises a request flag: a
  low-level hook that did the work itself would block the pump, and Windows drops
  a hook that does not return promptly. The poll loop notices the flag and runs
  the relayout on the main thread.
- A `relayout_active` flag disables the handler while a relayout is in flight, so
  a second press cannot start a concurrent one; presses during a relayout are
  ignored and the flag is cleared when it finishes.
- The new selection is drawn exactly like the first: `select` samples the whole
  pool (weighted, §10.4 — without replacement while unused items remain, and a
  repeated tileset repeats again) for the same tile count. `pack` is
  deterministic — the same tiles always pack to the same rects — so a candidate is
  only accepted when its layout differs from the one on screen (a sorted
  `(rect, media)` fingerprint). Up to 10 fresh samples are taken; if none differs
  the current tiles are kept and a warning is printed. The run is never killed by
  a relayout: a tile that fails to launch, never opens a window, or cannot be
  moved into place aborts it, tears down the tiles launched so far, and keeps
  the current ones.
- The new tiles are launched while the old ones are still up, so the desktop never
  shows through: each launches at a staging corner off any real desktop (mpv
  clamps `--geometry` to the Windows coordinate limit, so the corner is
  guaranteed off-screen), and a replacement that later fails can never flash
  above the old layout. Each new window is parked at the bottom of the z-order
  (`SetWindowPos`, `HWND_BOTTOM`) until every new window exists, then one move
  pass (`SWP_NOZORDER | SWP_NOACTIVATE`) puts them on their rects, and only
  then are all raised together (`HWND_TOPMOST` then `HWND_NOTOPMOST` — a plain
  `HWND_TOP` is
  silently ignored for any window not itself in the foreground, so only the
  foreground tile would ever surface), and only then are the old tiles stopped
  and unregistered. Windows are found by process id (`GetWindowThreadProcessId`),
  not by title: a relayout tile's title (`tyler-<x>x<y>`) can equal a live old
  tile's. The coverage check behind the raise counts a still-running old tile's
  window as a blocker only where it overlaps the replacement's rectangle: a
  replacement parked beneath an overlapping old tile is really hidden by it,
  while a tile elsewhere on screen is not. A raise that fails to stick is thus
  retried until the replacement sits above every overlapping old tile, or the
  attempts run out and the swap is not committed - the old layout is never
  retired on top of a replacement that did not reach the front.
- A stop request (ESC, Q or `Ctrl+C`) during a relayout ends it without
  waiting it out: the per-tile window wait and the raise retries poll the stop
  flag, and a stop request before the old batch is retired skips the
  retirement - both batches stay registered and `shutdown()` stops them
  concurrently under one deadline (§12b). The retirement itself runs through
  `KeyDispatch.stop_group`, the same one-thread-per-tile, one-shared-deadline
  machinery `stop_all` uses, so a tile whose pipe cannot be opened cannot
  stall the relayout behind serial retries.
- A relayout tile's rect origin can coincide with a still-running old tile's, so
  identity is the registry id, not the rect: every tile — first batch or relayout —
  carries a freshly drawn per-spawn id in its IPC pipe and playlist file names,
  `tyler-<pid>-<id>` and `temp_playlist_<pid>_<x>_<y>_<id>.m3u` (§11, §12b). Two
  mpv processes never own one pipe name.
- The z-order calls run on a private `user32` instance: setting `argtypes` on the
  shared `ctypes.windll.user32` would leak the `WINFUNCTYPE` callback signature to
  every other user of that instance in the process.
- Closing an old tile promotes the next window in the z-order to foreground,
  and activation raises it to the top of the normal band: if the console
  window is next in line, it ends up *above* the new tiles, covering them
  — the relayout race. `_sink_console()` drops the console window
  (`GetConsoleWindow`, walked up to its top-level window) to `HWND_BOTTOM`
  after the raise and again after the old tiles retire; once every old
  window is gone nothing can promote it again, so it stays behind.

### 12e. The seek keys: LEFT and RIGHT, stepping the video tiles by the seek interval

**LEFT** and **RIGHT** are bound on the same dispatch (§12a) and move the play
position of every tile whose renderer declared it seekable (`seekable = True`,
§13) — the `mpv-video` tiles — by the current seek interval, in percent of
the duration: LEFT backward, RIGHT forward. The interval starts at 1 % and
**UP**/**DOWN** move it along the ladder `SEEK_INTERVALS` (1, 2, 4, 8, 16,
32 %), capped at both ends; every UP/DOWN press announces the new interval
on the primary (topmost, leftmost) tile as `Seek interval: {interval}%`.
Every video tile launches at its own randomly drawn 0–90 % offset (§11) and
walks back or forward from there. Slideshow tiles are skipped entirely: they
cycle a playlist and have no single position to step through.

- The handlers only queue a step on the hook's pump thread — a `deque` of
  deltas, the relayout key's request-flag pattern one level richer: the poll
  loop drains the queue and sends `{"command":["seek",±interval,
  "relative-percent"]}` over each seekable tile's pipe (`KeyDispatch.seek`),
  where `±interval` is the interval in force at the press. The IPC runs off
  the pump thread, so a tile whose pipe is slow cannot stall the hook, and
  presses that land between polls accumulate instead of being dropped — a
  double LEFT is two interval steps, not one.
- `relative-percent` measures the step against the file's total duration, so
  every tile steps the same fraction regardless of its length. mpv snaps the
  target back to the previous keyframe (floor), so a step measures the
  interval ± one keyframe interval: a LEFT step can overshoot and a RIGHT
  step undershoot by up to the interval. The test fixtures encode with
  `-g 2` (a keyframe every two frames) so the snap stays under 3 % even on
  the 3-second files (docs/mpv-reference.md).
- The step wraps around the ends: `time-pos` and `duration` are read first
  and the target is taken modulo the duration, then sent as an absolute
  seek, so LEFT at 0:05 in a 1 h video with a 2 % interval lands at about
  00:58:53 and RIGHT past the end wraps to the beginning, rather than
  clamping at both ends like mpv's own `relative-percent` seek.
- The bound keys are swallowed like every other binding (§12a): mpv's own
  LEFT/RIGHT bindings (seek ±5 s) never see them, so a tile moves exactly the
  queued step.
- A tile whose pipe gives no reply simply does not move: `KeyDispatch.seek`
  returns its label the way `send_all` does, and the poll loop ignores the
  result — a missed step is not worth interrupting the run for.

### 12f. The mpv-messenger: pushing display text to a tile

`src/mpv_messenger.py` (`MpvMessenger`) pushes a string onto a live tile
through its JSON IPC pipe (§12b) — no subtitle file and no extra flag.
`show-text` draws the string through mpv's OSD layer; its duration
argument is in **milliseconds** (default 1000 ms), so `push()` converts
its seconds to ms — a bare `3` would flash for 3 ms, not 3 s.
`osd-align-x`/`osd-align-y` steer it (`left`/`top` puts it in the tile's
top-left corner, `center`/`center` is the default).
`push(text, alignment="center", duration=1.0, tile_id=None)` defaults to
the **topmost, then leftmost** live tile (smallest `rect.y`, then smallest
`rect.x`) and to centred text; `alignment="top-left"` sets
`osd-align-x`/`osd-align-y` to `left`/`top` for that one message and
restores `center`/`center` afterwards. `--osc=no` hides only the on-screen
controller, so it does not disable OSD text, and `--terminal=no`/
`--msg-level` only silence console output.

- **SPACE (§12d)** announces the relayout on the primary tile, top-left
  aligned, for 3 s: `creating new tileset from {len(pool)} with
  {tile_min} - {tile_max} tiles.` — `pool` is the candidate set (§10),
  and the count is drawn in `[tile_min, tile_max]` (§10.3). The message
  goes out before the new tiles are sampled, so it is up while the
  relayout runs.
- **LEFT/RIGHT (§12e)** show every seekable tile's new position on
  itself, centred, for 1.5 s: after the seek lands, `time-pos` and
  `duration` are read with `get_property` and shown with `show-text`
  as `position / total` in human-readable form (`02:32 / 1:30:10`;
  `m:ss`, or `h:mm:ss` past an hour — fractional seconds dropped).
  Slideshow tiles are skipped, exactly as the seek itself is.
- `tests/unit/test_mpv_messenger.py` covers target selection, both
  alignments and the timestamp formatting against stub IPC pipes;
  `KeyDispatch.get_property` is covered in `tests/unit/test_exit_hook.py`.

---

[← Back to tyler-spec.md](../tyler-spec.md)
