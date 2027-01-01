# tyler specification

Chapters §1–§3 are the contract in full below, other chapters have their own spec document under [`docs/subspecs/`](subspecs/) and are only summarized here.

## 1. Overview

`tyler.py` is a Windows 11 x64, Python 3.15 command-line program with **no GUI**. It has three modes:

- **`scan`** — recursively walk the media directories named in a YAML config, probe each supported media file with `ffprobe`, and write one cache file per configured top directory (a file entry probes only that file, §9b).
- **`run`** — pick a random weighted selection of cached media, pack the primary monitor's **work area** with non-overlapping rectangles — one per tile, each sized to that item's aspect ratio — and launch one borderless renderer window per rectangle. Only `run <path>` scans first (§4a); a plain `run` with no usable cache exits 3 and asks you to run `scan` first. `run <file>...` tiles only the named files, never the rest of their folders (§4a, §16f).
- **`setup`** — write (or, with `--remove`, delete) the registry verbs that put `tyler run` in Explorer's folder right-click menu, for the folder icon and for the space inside a folder (§16).

The config lists **renderers as a group**, so more than one runs at once: a tile is
launched by the renderer whose `file-extensions` contains that file's extension. V1 ships
two, both mpv (`src/renderers/mpv_video.py`, `src/renderers/mpv_slideshow.py`):

- **`mpv-video`** claims video containers, plus the GIFs that actually move: one file per
  tile, looping forever.
- **`mpv-slideshow`** claims still images — GIF included, but only single-frame ones — and
  turns every group of images that share an aspect ratio into **one tile with a playlist**.
  A tile therefore shows pictures of the same shape, never a still glued onto a multi-minute
  video loop.

mpv decodes a GIF as video when it has more than one frame and as an image when it has one
(measured: a one-frame GIF exits after `--image-display-duration`, a 20-frame GIF exits at
its own length). The scan records the length of one loop as the file's duration and leaves a
single-frame file's duration empty, which is what the two renderers use to split GIFs
(§13.3). Both kinds still share one probe, one cache file and one pool. **IrfanView is not a V1 dependency** — it is the
example of a non-mpv renderer a V2 could add.

Tiles have no window decorations. Rectangles never overlap and never leave a tile's media distorted: pixels the layout does not cover are the desktop showing through, and V1 accepts that in exchange for aspect fidelity (§10.5).

---

## 2. Environment & dependencies

| Item | Requirement |
|---|---|
| OS | Windows 11, 64-bit |
| Python | 3.15.x, launched as `py tyler.py` or `python tyler.py` |
| Third-party packages | `pyyaml` only |
| Standard library used for OS work | `ctypes` (Win32 monitor/work-area query), `subprocess`, `random`, `math`, `os`, `sys`, `argparse`, `importlib`, `shutil`, `winreg` (§16) |
| External binaries | `mpv` (renderer) and `ffprobe` (probing), **resolved from PATH** — there is no config key for either. `scan` needs `ffprobe`, `run` needs `mpv`; whichever the mode needs is looked up with `shutil.which` before any work, and is exit 4 with the name in the message if it is not there |
| Verified on the target machine | `mpv` resolves to `~\Downloads\mpv\mpv.COM` (the folder also holds `mpv.exe`) and `ffprobe` to `C:\ProgramData\chocolatey\bin\ffprobe.EXE`; both run from PATH |

`ffprobe` may be ffmpeg 4.2.3 or later; the probe command is version-independent (JSON output).

---

## 3. Project layout

```
tyler.py               # entry point: parse args, load config, dispatch to a mode
src/
  cli.py               # argument parsing and the optional media paths
  config.py            # config structure, defaults, default-file generation, validation
  media.py             # Rect, MediaItem, ratio labels, media-path resolution
  cache.py             # cache naming, CSV rows and the scan lock
  mode_scan.py         # scan mode
  mode_run.py          # run mode
  mode_setup.py        # setup mode: the Explorer folder-menu registry verbs
  exit_hook.py         # ESC/Q handling: the keyboard hook and the key→action dispatch
  mpv_ipc.py           # named-pipe client for mpv's JSON IPC
  mpv_messenger.py     # mpv-messenger: push display text to a tile over its IPC pipe (§12f)
  renderers/
    __init__.py
    _mpv_base.py       # shared launch/terminate and the flags both mpv renderers use
    mpv_video.py
    mpv_slideshow.py
  layouts/
    __init__.py
    pack.py
docs/
  tyler-spec.md        # this document: the V1 contract
  mpv-reference.md     # every mpv flag the renderers pass
tests/
  README.md            # how to run each suite and what it proves
  tct/                 # experiments (gitignored)
  test.yml             # fixture config
  testcache/           # folder for temporary fixture files (gitignored, auto wiped)
  testmedia/           # fixture media (solid-colour videos, a broken file)
  testtools/           # make_media.py fixture generator
  unit/                # unittest suite: renderers, layouts, cache row format
  functional/          # unittest suite: CLI behaviour, scan/cache, lifecycle, windows
  proofs/              # measurement scripts that are not unittest tests (§15 item 10, pack sweep, pixel alignment)
```

Both suites run with `cd tests && python -m unittest` and resolve their own paths, so no
fixture path depends on the current directory. There is no binary stub: `mpv` and `ffprobe` are resolved from PATH, so the checks use the real binaries installed on the development machine.

`docs/mpv-reference.md` is the only external-tool reference in V1, and both mpv renderers share it: every flag used in either launch command must have a row there. A renderer plugin added later ships its own `docs/<name>-reference.md`.

---

## 4. Command line

CLI grammar, the flag table, validation order, and what the positional `path` arguments (any number) override for a single invocation (§4a).
[Full chapter → subspecs/command_line.md](subspecs/command_line.md)

## 5. Exit codes

The complete exit-code table (0–5): every condition that triggers each code, and the rule that it must agree with the flag table.
[Full chapter → subspecs/exit_codes.md](subspecs/exit_codes.md)

## 6. Config file

The YAML config: required keys, grouped sections, validation rules, renderer-specific keys (§6a), and the generated default scaffold (§6b).
[Full chapter → subspecs/config_file.md](subspecs/config_file.md)

## 7. Top directory and cache file naming

How each `media-paths` entry maps to a top directory and to its digest-named `__media.cache` file, including the `normalize()` rules and `# root=` header semantics.
[Full chapter → subspecs/cache_naming.md](subspecs/cache_naming.md)

## 8. Cache file format

The cache CSV schema: header lines, quoting rules, and the meaning of every field (relpath, WxH, ratio, weight, duration).
[Full chapter → subspecs/cache_format.md](subspecs/cache_format.md)

## 9. Scan mode

Candidate collection, cache reuse and cross-cache matching, parallel ffprobe probing, cache writes, progress output, and the scan-directory lock.
[Full chapter → subspecs/scan_mode.md](subspecs/scan_mode.md)

## 10. Run mode

Work-area query, pool building, weighted tile selection, the `pack` layout algorithm and plugin contract (§10.5), and the strict aspect pass (§10.6).
[Full chapter → subspecs/run_mode.md](subspecs/run_mode.md)

## 11. Launching a tile

The exact mpv command lines and flags for both renderers, geometry mapping, and the generated-playlist fallback for long slide lists.
[Full chapter → subspecs/launching_a_tile.md](subspecs/launching_a_tile.md)

## 12. Lifecycle & failure handling

The poll loop and failure budget, the ESC/Q exit-key hook (§12a), IPC-first tile stopping (§12b), `--dry-run` output (§12c), the SPACE relayout key (§12d), the LEFT/RIGHT seek keys (§12e), and the mpv-messenger (§12f): `show-text` over the IPC pipe, defaulting to the topmost, leftmost tile, centred or top-left.
[Full chapter → subspecs/lifecycle_and_failure_handling.md](subspecs/lifecycle_and_failure_handling.md)

## 13. Renderer plugin contract

The `Renderer` plugin API and discovery, `--only` filtering, tile grouping (§13.2), `claims()` dispatch for shared extensions (§13.3), and layout plugins (§13.4).
[Full chapter → subspecs/renderer_plugin_contract.md](subspecs/renderer_plugin_contract.md)

## 14. Known risks to verify during implementation

Implementation risks measured on the development machine: pixel alignment, Windows minimum window sizes, and PATH resolution of the mpv/ffprobe shims.
[Full chapter → subspecs/known_risks.md](subspecs/known_risks.md)

## 15. Acceptance checks

The required end-to-end acceptance checks to run against the implemented program, with the measured results on the development machine.
[Full chapter → subspecs/acceptance_checks.md](subspecs/acceptance_checks.md)

## 16. Setup mode: the folder context menu

Where `tyler run` is registered in Explorer's folder menus, the command line written, the menu icon, the SendTo entry for multi-selections, the name-collision rule, and `--remove`.
[Full chapter → subspecs/context_menu.md](subspecs/context_menu.md)
