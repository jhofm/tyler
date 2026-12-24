## 6. Config file

Default path: `~/.tyler/config.yml` (`~` = user home; either separator works). All config
parsing, defaults and validation live in `src/config.py`. `tyler.py` is only the entry
point: it parses the command line (`src/cli.py`), loads the config and dispatches to
`scan()` in `src/mode_scan.py` or `run()` in `src/mode_run.py`.

Keys are **grouped by subject**, so each renderer carries its own options instead of a
flat global list:

```yaml
media-paths: []                       # required

# tile renderers to use, at the same time when more than one is listed
renderers:
  - type: mpv-video                   # the filename in src/renderers/
    file-extensions: [mp4, mkv, mov, png, jpg]   # defaults come from the renderer

# currently used tile layout strategy
layout:
  type: pack
  min-cell: 60
  tile-min: 6
  tile-max: 15

# scan mode
scan:
  cache-dir: '~\.tyler\.cache'
  max-depth: 50
  file-extensions: [mp4, mkv, mov, png, jpg]
```

**Required key: `media-paths`.** It is missing when absent, null, or an empty list, and
`load_config` exits 2 naming it:

```
error: config is missing required values: media-paths — edit ~\.tyler\config.yml
```

**The binaries are not config keys.** Both must be on the system or user PATH; tyler
resolves them at startup with `shutil.which` and exits 4 naming the one the mode needs
(`ffprobe` for `scan`, `mpv` for `run`).

`scan` and `run` both run this validation before touching the filesystem — plugin modules
are imported during it too — so neither mode can start with an incomplete config.

### 6a. Renderer-specific keys

`Renderer.get_default_config()` returns the keys that renderer accepts and their default
values. `file-extensions` is the only key every renderer must declare; a renderer with
more knobs adds them to that dict and the loader merges the config entry over them, with
no change to `src/config.py`. `mpv-slideshow` declares `slide-duration` (1 s), `min-images`
(1) and `max-images` (100).

Optional `Renderer.validate(options)` checks those keys and raises `ValueError` on an
unusable value; the loader turns that into exit 2, so a bad renderer key is reported before
either mode touches the filesystem.

- `type` is the renderer filename: `mpv-video` → `src/renderers/mpv_video.py` (`-` and `_`
  are interchangeable in the config).
- A key the renderer does not declare is **warned about and ignored** — never an error,
  so a config written for a newer renderer still runs on an older one.
- The renderer that gets a tile is the **first** entry whose `file-extensions` contains the
  file's extension **and** whose `claims()` accepts that file (§13.3). Two entries claiming
  the same extension produce a warning naming both — but only when neither can tell the
  files apart: GIF is claimed by both mpv renderers on purpose and split by the animation,
  so it warns nothing.
- `renderers` may be omitted entirely: then every plugin in `src/renderers/` is used, with its
  defaults. An empty list is an error (exit 2), and so is listing the same renderer type
  twice — a renderer gets exactly one entry. Types are compared by module name, so
  `mpv-video` and `mpv_video` count as the same renderer and cannot each have an entry.
- Renderer options are config-only — no CLI flag overrides them (§4 overrides only the tile-count bounds).
- `mpv-slideshow`'s three knobs: `slide-duration` (seconds per image, finite and > 0 — YAML `.inf` would make mpv hold the first slide forever and `.nan` stops the tile, so both are exit 2), `min-images` (a ratio group smaller than this is not tiled, warned), `max-images` (a group is split into chunks of at most this many slides). It is not a command-line cap: `_mpv_base.py` measures the serialized argv and, when it would exceed Windows' CreateProcess limit, launches mpv from a temporary playlist file (§13.2). `min-images > max-images` is an error.

### 6b. Generated default config

When `--config` is **not** given and no file exists at the default path, tyler writes the
scaffold below, prints a warning naming it, and then exits 2 with the missing-key message —
unless a `path` argument names a directory (§4a), in which case the scaffold is created and
that directory is scanned and tiled in the same invocation. An existing config is never
rewritten, and an explicit `--config` path is never created (§4: exit 2). The scaffold is
written to a temp file in the same directory and **published atomically**: `os.rename`
runs only after the write completes, so a concurrent reader never sees the path exist
before the file is complete. On Windows `os.rename` fails rather than overwriting, so a
config that appears between the existence check and the publish — a second tyler started
in the same second — is kept as-is and reported as already there; the temp scaffold is
dropped, and the temp file is removed on every failure path. Anything else that goes
wrong (no permission, a directory at that path) is exit 2. The renderer
entries and the scan extension list are **collected from the renderers that actually
exist**: `config.default_config_text()` imports every module in
`src/renderers/` and calls `get_default_config()` on it — a scaffold generated before a
renderer's defaults changed keeps its old lists, so delete the file to regenerate it. Every
renderer key except `file-extensions` is emitted through `yaml.safe_dump` rather than
string interpolation, so a default that is not a plain scalar (a list, a string containing
`:` or `#`) is written quoted exactly as the loader reads it back.

```yaml
# tyler configuration.
# Fill in media-paths, or skip the file and name directories as arguments:
# py tyler.py run C:\Media D:\MoreMedia
# mpv and ffprobe are not config keys: they must be on PATH.
media-paths: []

# tile renderers to use, at the same time if more than one is listed;
# type is the filename in src/renderers/, its keys come from that renderer.
renderers:
  - type: mpv-slideshow
    file-extensions: [bmp, gif, jpeg, jpg, png, tif, tiff, webp]
    slide-duration: 1.0
    min-images: 1
    max-images: 100
  - type: mpv-video
    file-extensions: [avi, flv, gif, m2ts, m4v, mkv, mov, mp4, mpeg, mpg, mts, ogv, ts, webm, wmv]

# currently used tile layout strategy
layout:
  type: pack
  min-cell: 60
  tile-min: 6
  tile-max: 15

# scan mode: file-extensions defaults to the union of the renderers'
# extensions, so nothing is probed that no renderer can display.
scan:
  cache-dir: ~/.tyler/cache
  max-depth: 50
  workers: 8          # ffprobe processes; capped at the core count
  file-extensions: [avi, bmp, flv, gif, jpeg, jpg, m2ts, m4v, mkv, mov, mp4, mpeg, mpg, mts, ogv, png, tif, tiff, ts, webm, webp, wmv]
```

The empty `media-paths` is deliberate: the scaffold tells the user exactly what to fill in.
`workers` is written as the machine's own default — `min(8, os.cpu_count())` at the moment the
file is generated — so the number above is an example, not a constant.

Rules:

- `media-paths` is **required** and non-empty (missing or empty → exit 2, naming the key). It may contain directories *or* individual files; a file entry contributes its **containing directory** as its top directory.
- Entries are expanded (`~` → home), resolved to absolute paths, and deduplicated by the OS's own case rule (`os.path.normcase`: case-insensitive on Windows, but `Straße` and `Strasse` stay distinct; first occurrence wins). A **relative** entry is resolved against the **current working directory** — where tyler was launched from — exactly like the `path` argument (§4), so `media-paths: [media]` means the `media` directory under the shell's cwd; use an absolute entry for a directory that must be found wherever tyler is launched.
- A non-existent entry is **skipped with a warning**, not an error.
- `renderers` is a list of entries (a bare string is shorthand for `{type: <name>}`). Unknown renderer type → exit 4, printing the modules present in `src/renderers/`; a renderer without `get_default_config` → exit 4.
- `file-extensions` is the renderer's claim on file types, and it is **per renderer**: `scan` probes what `scan.file-extensions` lists, a tile goes to a renderer only if that renderer lists the extension **and** its `claims()` accepts the file (§13.3). GIF is claimed by both mpv renderers — the animation decides which one gets it — so a type no renderer claims is never even walked.
- `layout.type` names the layout plugin (`src/layouts/<name>.py`), default `pack`. `layout.min-cell` is the smallest acceptable tile side in pixels (default 60); the packer relaxes it only when no packing fits it. `layout.tile-min` / `layout.tile-max` bound the tile count (6 / 15). An unknown layout type → exit 4. A bare `layout: pack` string is still accepted; the other keys take their defaults.
- `scan.cache-dir`, `scan.max-depth` (int, ≥ 0), `scan.workers` and `scan.file-extensions` control the scan. `file-extensions` defaults to the union of the renderers' lists. A cached file whose extension **no** renderer claims is skipped with a warning when the run pool is built. A relative `cache-dir` is resolved against the current working directory like a `media-paths` entry.
- `scan.workers` (int, ≥ 1) is the number of concurrent ffprobe probes; the default is `min(8, os.cpu_count())`, and a value above the core count is **capped to the core count with a warning** rather than rejected. A non-integer or a value below 1 → exit 2.
- `mpv` and `ffprobe` are looked up on PATH (`shutil.which`) at startup, per mode: `scan` resolves `ffprobe`, `run` resolves `mpv`. Not found → exit 4, e.g. `error: ffprobe is not on PATH — scan needs it. Install ffprobe and add its folder to PATH.` The resolved file must end in `.exe`, `.bat`, `.cmd` or `.com` — `CreateProcess` rejects a script (`.py` → `WinError 193`), so an unusable suffix is also exit 4 rather than a traceback. A resolved `.com` is a launcher shim that starts the real player as a **separate child process** (§14): `require_on_path` first resolves a matching `.exe` — next to the shim or elsewhere on PATH — and when none can be resolved, exits 4 naming the orphan risk instead of launching the shim, because terminating tyler's handle would leave the shim's child window on screen. There is no way to point tyler at a binary that is not on PATH.
- Extension matching is by **lower-cased suffix** after the final `.`; a leading dot in a config list (`[.png]`) is the same as `[png]`. A file in no renderer's list is not a tile; a file outside `scan.file-extensions` is never even walked.
- Invalid YAML, a config file of zero bytes (no top-level mapping), a non-integer `scan.max-depth`/`scan.workers`/`layout.min-cell`/`layout.tile-min`/`layout.tile-max`, or a section that is not a mapping → exit 2. **`layout.tile-min` must be 1..60 and `layout.tile-max` 2..60** — the config keys carry the same bounds as `--tile-min`/`--tile-max` (§4), so `tile-min: 100` in a config is exit 2 naming the key, not an absurd `n`; `tile-min > tile-max` from the config is exit 2 as well (from the CLI it is exit 1, §4 rule 5). A `media-paths` value that is not a non-empty list of path strings (a bare `media-paths: D:\Media` would otherwise be walked one character at a time) and a `scan.cache-dir` that is not a path string are the same kind of error. **Floats are rejected, never truncated**: `min-cell: 2.9` and `workers: .inf` are exit 2, while a quoted integer (`min-cell: "60"`) is accepted. Renderer options are checked the same way (`min-images: 2.5` → exit 2); `slide-duration` is the one key that may be a float.

---

[← Back to tyler-spec.md](../tyler-spec.md)
