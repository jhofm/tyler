## 13. Renderer plugin contract

`src/renderers/<name>.py` defines a class named `Renderer`:

```python
# src/renderers/mpv_video.py
class Renderer(MpvRenderer):
    @staticmethod
    def get_default_config() -> dict: ...
    def validate(self, options: dict) -> None: ...      # optional; raise ValueError -> exit 2
    def group(self, items: list[MediaItem]) -> list[list[MediaItem]]: ...   # optional
    def command(self, item: MediaItem, rect: Rect, cfg: Config,
                tile_id: str, *, staged: bool = False) -> list[str]: ...
    def launch(self, item: MediaItem, rect: Rect, cfg: Config,
               tile_id: str, *, staged: bool = False) -> subprocess.Popen: ...
    def terminate(self, proc: subprocess.Popen) -> None: ...
```

- `get_default_config()` returns that renderer's config keys and their default values; `file-extensions` is the one every renderer must declare (§6a). A renderer that does not define it → **exit 4**: `renderer 'mpv-video' does not define get_default_config()`.
- `launch` builds the command, starts the process, and returns the handle. It must not block.
- `terminate` is called on every handle during SIGINT cleanup and must be safe to call on an already-exited process.
- `command(item, rect, cfg, tile_id, *, staged=False) -> list[str]` returns the exact argv. `tile_id` is the registry's per-instance id (§12d): every tile gets its own IPC pipe name and, on relayout, its own temp playlist file. Core passes it to **both** `command` and `launch`; `launch` also receives the keyword-only `staged` flag that parks a replacement window off-screen until every replacement is ready (§12d) — a renderer that drops either raises `TypeError` at launch. `launch` uses `command`, and `--dry-run` prints it — a renderer without `command` cannot be inspected before launch, so it is part of the contract.
- Discovery: each `renderers` entry's `type` maps to `src/renderers/<type>.py`, imported with `importlib` (`-` ↔ `_`). Missing module or missing `Renderer` class → **exit 4**, printing the modules present in `src/renderers/`.
- `--only NAME` (run mode, repeatable) narrows the config's `renderers` list to the named plugin
  types before the pool is built, so claiming, grouping and launching all see the shortened list;
  `-` and `_` are interchangeable (§6). A name that is not a module in `src/renderers/`, or one that
  matches no configured renderer, is **exit 1**. `scan` mode ignores the flag with a warning.
- Which renderer handles a file is decided by `file-extensions` and, when several renderers list the same extension, by the renderer's own `claims(item)` (§13.3). A cached file no renderer will play is skipped with a warning when the pool is built, and so is a cached row whose file has since been deleted: the row stays in the cache (§8) so a restored file keeps its edited weight, but nothing is ever tiled from a path that is not on disk. Each tile carries the renderer that claimed it, so grouping never loses the owner (§13.2).
- Each renderer ships `docs/<name>-reference.md` documenting the flags it uses. Both mpv renderers share `docs/mpv-reference.md` because the only differences are the loop flags and the media arguments (§11).
- Optional class attribute `seekable` (default `False`): when `True`, the LEFT/RIGHT keys (§12e) step the tile's play position over its IPC pipe (`KeyDispatch.seek`). `mpv-video` declares it; `mpv-slideshow` does not — a playlist has no single position to step through. A renderer that omits the attribute is not seekable.

### 13.1 Shared mpv base

`src/renderers/_mpv_base.py` holds `MpvRenderer`, the superclass both mpv renderers use: `command()` emits the flags common to every mpv tile (§11, "flags common to both"), `launch()` is `subprocess.Popen(command(...), stdout=DEVNULL, stderr=DEVNULL)`, and `terminate()` is `terminate()` → `wait(timeout=5)` → `kill()`. A renderer adds to `command()` and passes extra media arguments; it must not reimplement `launch`/`terminate`, so cleanup behaves identically for every mpv tile.

### 13.2 Tile grouping — `group()`

An optional `group(items)` turns the files a renderer claims into tiles **before** the layout runs (core: `build_tiles`, §10.2). A renderer without it gets one tile per file.

- Return a list of groups; each group becomes one tile whose playlist is the rest of the group (`MediaItem.slides`).
- Groups must be **disjoint** and drawn only from the renderer's own claimed files.
- A file the renderer deliberately drops (a group too small for `min-images`, §6a) is warned, not tiled.
- The tile's dimensions are the **largest** slide in the group, so the rect chosen for it is the one the most pixels fit; every slide in the group is within 1 % of that ratio, so the rect fits all of them.
- The group's `weight` is the sum of its members' weights, so a slideshow competes for tiles like a single file does.

`mpv-slideshow`'s implementation: sort the claimed images by float ratio, take each maximal run whose members stay within 1 % of the run's first ratio as one group, warn and drop runs smaller than `min-images`, and cut the rest into consecutive chunks of at most `max-images` (sorted by path, so the split
is deterministic). `tests/unit/test_renderers.py` checks the grouping itself and
`tests/functional/test_slideshow_cli.py` the commands it produces, including that no file
lands in two tiles.

**Probing is core, not per-renderer**: the scanner always uses `ffprobe` found on PATH. A future renderer needing a different probe adds its own `probe()` and the scan section is amended at that point.

### 13.3 Claiming a file when two renderers share an extension

`claims(item) -> bool` (default `True` on `MpvRenderer`) is the second half of a renderer's
claim: the config entry whose `file-extensions` contains the extension **and** whose plugin
accepts the file gets the tile, so listing renderers in a different order does not change the
split. GIF is the shared extension in V1:

| file | ffprobe | `mpv-video` | `mpv-slideshow` |
|---|---|---|---|
| animated GIF (≥ 2 frames) | duration = length of one loop, e.g. `0.8` | claims it, loops with `--loop-file=inf` | declines |
| single-frame GIF | no duration recorded | declines | claims it, timed by `slide-duration` |

`tests/functional/test_gifs.py` measures both directions; a GIF declined by every renderer
that claims `gif` is skipped with the "no renderer will play" warning (§13, the renderer
dispatch bullet).

The duplicate-extension warning is decided by a **declaration**, never by probing: a plugin
that shares an extension on purpose says so with `shared_extensions() -> set` (both mpv
renderers return `{"gif"}`), and the warning is suppressed only when *both* sides declare it.
Config loading never calls `claims()` — a predicate that reads `item.width` or its own
options would be handed a made-up file and could crash the load or hide a real conflict.
`claims(item)` always receives an **absolute** `item.path`: a cache row stores the path
relative to the media root, and `load_pool` builds the absolute-path item before dispatch,
so a predicate that inspects the file itself sees the file the tile will play, not a
cwd-relative guess (§14).

A tile keeps the renderer that built it (`MediaItem.renderer`): `group()` changes weight,
duration and path, so re-running `claims()` on the tile could decline a group its renderer
happily assembled. Launch, `--dry-run` and relaunch all use that recorded owner.

### 13.4 Layout plugins

`src/layouts/<name>.py` defines a class `Layout` with `plan(W, H, items, cfg) -> list[Rect]` (contract in §10.5). Discovery is identical to renderers: `importlib` on the module named by `layout.type`; a missing module or missing `Layout` class → **exit 4**, printing the files present in `src/layouts/`.

---

[← Back to tyler-spec.md](../tyler-spec.md)
