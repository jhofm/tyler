# AGENTS.md

**tyler** fills a Windows work area with mpv-rendered tiles. `scan` walks `media-paths` and
caches dimensions/aspect ratios with ffprobe; `run` picks `n` items, packs them into rects
and launches one mpv window per tile. `docs/tyler-spec.md` is the authoritative spec — read
the relevant section before changing behaviour, and keep it in sync.

## Restrictions

- No changes to OS settings or files outside the working directory without explicit permission!
- No git resets, rebases or pushes. create commits only when explicitly told.
- Only one concurrent agent on this machine; never spawn multiple subagents at once.
- Never create todos!

## Files

|Path|Role|
|---|---|
|`tyler.py`|entry point only: args, config load, mode dispatch, Ctrl+C|
|`src/cli.py`|parser, flag validation, `resolve_targets` for the positional paths|
|`src/config.py`|config structure/defaults/scaffold/validation, exit codes, `resolve_path`, `load_plugin`, `require_on_path`|
|`src/media.py`|`Rect`, `MediaItem`, `ratio_label`, `top_dirs`|
|`src/cache.py`|cache naming, CSV rows, scan-dir lock|
|`src/mode_scan.py`|scan mode: crawl, parallel ffprobe, cache write|
|`src/mode_setup.py`|setup mode: the HKCU shell verbs that put `tyler run` in Explorer's folder menus, plus the SendTo shortcut that tiles a whole selection in one process|
|`src/mode_run.py`|run mode: work area, pool, selection, rect validation, launch loop|
|`src/exit_hook.py`|ESC (0x1B)/Q (0x51) stop hook; `KeyDispatch.stop` = mpv `quit` over IPC, fallback `renderer.terminate()`|
|`src/mpv_ipc.py`|named-pipe JSON IPC client (`quit`, `keypress`, any command); pipe names carry the tyler pid and the tile's registry id, replies matched by `request_id`|
|`src/tiles.py`|`TileRegistry`: thread-safe id → {proc, hwnd, ipc, lifecycle state} for every spawned mpv instance; `new_tile_id()` draws the CSPRNG ids entries are keyed by|
|`src/renderers/_mpv_base.py`|shared `MpvRenderer`: flag table, `command()`, `launch()`, `terminate()`, `claims()`|
|`src/renderers/mpv_video.py`|one file per tile, `--loop-file=inf`; claims animated GIFs|
|`src/renderers/mpv_slideshow.py`|ratio-grouped image playlists, `--loop-playlist=inf`; claims single-frame GIFs|
|`src/layouts/pack.py`|the only layout plugin; returns exactly `n` rects|
|`docs/mpv-reference.md`|every mpv flag tyler passes, quoted from `mpv --help`, with measurements|
|`tests/`| unittests and proofs, further detail at `tests/README.md`|

## Interaction points

- `scan(cfg, refresh, verbose)`, `run(cfg, dry_run, verbose, seed)`;
  `load_config(path, media_paths=None)` → `Config`, `ensure_default_config()` (scaffold
  written only if the default path is absent). Probing parallelism: `scan.workers`.
- Any number of positional `path` arguments override `media-paths` for that invocation
  only. In `run` mode they are scanned first (`tyler.py` main), so `run <path>...` writes
  a cache before tiling; without any, `run` never scans. Nonexistent `path` → exit 1
  (`resolve_targets`); an invalid config entry is only a warning + skip. (spec §4a)

## Pitfalls hit here

- **ctypes truncates 64-bit handles by default**: every Win32 binding must set
  `argtypes` and `restype` with pointer-sized types (`c_void_p` / `wintypes.HWND`)
  for every HWND/HANDLE argument *and* return — the default `c_int` silently
  truncates a 64-bit handle to a different window, or crashes. Two related traps:
  never re-wrap a handle (`c_void_p(c_void_p(x))` raises `TypeError`, which ctypes
  swallows per call and silently breaks an enumeration callback), and set
  signatures on a private `WinDLL` instance so they never leak into another
  module's callback type (a `WINFUNCTYPE` argtype breaks a `CFUNCTYPE` caller
  with `ArgumentError`).
- **`RegDeleteKey` refuses a key that still has subkeys** (`ERROR_ACCESS_DENIED`,
  measured on this machine): `mode_setup.Registry.delete` recurses into the children
  first. Value deletion likewise needs a handle opened with `KEY_ALL_ACCESS`.
- **`SetWindowPos(HWND_TOP)` is silently vetoed for background windows**: a move that
  would place a window above the current foreground window is ignored — and still
  returns True — unless that window is itself the foreground one, even when the
  caller's process owns the foreground. Raise with `TOPMOST` then
  `NOTOPMOST` (`mode_run.py` `set_window_zorder`): TOPMOST is never vetoed, and
  NOTOPMOST lands the window at the top of the normal band without topmost
  semantics or focus changes.
- **PATH resolution**: `shutil.which("mpv")` returns `mpv.com`, a shim that spawns
  `mpv.exe` as a child; killing the handle leaves the window on screen.
  `config.require_on_path()` prefers the sibling `.exe` — don't bypass it.
- **Tests inject Q, never ESC**: `keybd_event` writes into the system keyboard stream, so
  an injected ESC is seen by whatever terminal host owns the console (oh-my-pi aborts the
  running request); Q only reaches the prompt.
- **Focus tests force the foreground themselves**: `functional.test_exit_key` cases inject
  keys only after `tile_driver.focus_target` verifies the target window is foreground.
- **No visual verification**: screenshots return desktop colours; vision is disabled — no
  image can be inspected. Prove rendering via measurable proxies: window rects
  (`tests/functional/test_window_geometry.py`, GetWindowRect), mpv exit timings, playlist
  argv. `tests/proofs/pixel_alignment.py` prints `inconclusive` rather than failing.
- **Plugins** import as `src.renderers.<name>` / `src.layouts.<name>`
  (`config.load_plugin`): new plugins go in those packages, not the repo root; `tyler.py`
  is the only script there.
- **Cache is CSV**, `QUOTE_ALL` rows with doubled quotes: parse with `csv.reader`, never
  `line.split(",")`. One file per top dir:
  `<normalize(top)>_<md5 of resolved path>__media.cache`.
- **Config relative paths** resolve against the current working directory (where tyler
  was launched from), not the checkout directory; each positional `path` is
  cwd-relative too; `~` is expanded (`config.resolve_path`).
- **The default config is never rewritten**: after renderer defaults change, an existing
  `~\.tyler\config.yml` keeps stale values — delete it to regenerate.
- **Windows silently enlarges** windows below 136x39 px (`mode_run.py` `MIN_WINDOW_WIDTH/HEIGHT`),
  which breaks tiling; pack enforces that floor, so rects can exceed `layout.min-cell`.
- **GIFs are claimed by both renderers** via `Renderer.claims(item)`: ≥ 2 frames →
  `mpv-video` (loops), single frame → `mpv-slideshow`.
- `tests/tct`; delete before a run that must re-probe. 
  `tests/proofs/pack_sweep.py` takes minutes — run only when layout geometry is in scope.
- Requires `mpv.exe` and `ffprobe` on PATH
  `pyyaml` for the program, Pillow only for the pixel-alignment proof.
