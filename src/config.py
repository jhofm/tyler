"""tyler configuration (docs/tyler-spec.md §6): structure, defaults, the generated
default file, parsing and validation.

The file is grouped by subject:

    media-paths:  required, non-empty list of directories or files — absolute, `~`,
                  or relative to the working directory (see `resolve_path`)
    renderers:    list of renderers in use at the same time
    layout:       the layout plugin and its options
    scan:         the scan mode's options

Each renderer declares its own keys and defaults through
`Renderer.get_default_config()`, and the generated default config collects them from
every plugin in `renderers/` — adding a renderer or a knob never requires editing
this file. A renderer may check its own values with `Renderer.validate()`, which
raises ValueError and becomes a config error here.

The binaries are not config keys: `mpv` and `ffprobe` are found on PATH at startup
(`require_on_path`). `scan` needs `ffprobe`, `run` needs `mpv`; whichever one the mode
is missing exits 4 naming it. The only required config key is `media-paths`.
"""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass

try:
    import yaml
except ImportError:
    sys.stderr.write("error: pyyaml is required (py -m pip install pyyaml)\n")
    sys.exit(4)

# ---------------------------------------------------------------- exit codes (spec §5)
EXIT_OK = 0
EXIT_CLI = 1
EXIT_CONFIG = 2
EXIT_NOTHING = 3
EXIT_BINARY = 4
EXIT_RUNTIME = 5

# ---------------------------------------------------------------- paths & defaults
# Plugins live in this package: src/renderers and src/layouts. PLUGIN_ROOT is the
# directory they are listed from, PLUGIN_PACKAGE the dotted path they are imported by.
PLUGIN_ROOT = os.path.dirname(os.path.abspath(__file__))
PLUGIN_PACKAGE = __package__ or "src"
RENDERERS = "renderers"
LAYOUTS = "layouts"

DEFAULT_CONFIG = "~/.tyler/config.yml"
DEFAULT_CACHE_DIR = "~/.tyler/cache"
DEFAULT_MAX_DEPTH = 50
DEFAULT_TILE_MIN = 6
DEFAULT_TILE_MAX = 15
DEFAULT_LAYOUT = "pack"
DEFAULT_MIN_CELL = 60

REQUIRED_KEYS = ("media-paths",)
EXECUTABLE_EXTS = {".exe", ".bat", ".cmd", ".com"}
KNOWN_RENDERER_KEYS = ("file-extensions",)
KNOWN_LAYOUT_KEYS = ("type", "min-cell", "tile-min", "tile-max")
KNOWN_SCAN_KEYS = ("cache-dir", "max-depth", "file-extensions", "workers")


def warn(msg: str) -> None:
    print(f"warn: {msg}", file=sys.stderr)


def fail(code: int, msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def default_workers() -> int:
    """Probe concurrency when nothing is configured: min(8, cores), never below 1."""
    return max(1, min(8, os.cpu_count() or 1))


def resolve_workers(value: int, source: str) -> int:
    """Clamp a requested probe count to the core count (§6c), warning when it is capped.

    `source` names where the value came from, for the warning: "scan.workers" or
    "--workers". A machine reporting no core count (os.cpu_count() is None) caps at 1.
    """
    cores = os.cpu_count() or 1
    if value > cores:
        warn(f"{source} {value} exceeds the {cores} CPU core(s) available — capped to {cores}")
        return cores
    return value


class ConfigError(Exception):
    """The config cannot be used. `code` is the exit code tyler must return."""

    def __init__(self, message: str, code: int = EXIT_CONFIG):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- config structure
@dataclass
class RendererConfig:
    """One entry of the `renderers` list: the plugin type plus its own keys.

    `options` holds every renderer-specific key, with the defaults from
    `Renderer.get_default_config()` filled in for the ones the file omits.
    """
    type: str
    options: dict

    @property
    def file_extensions(self) -> set:
        return self.options.get("file-extensions", set())


@dataclass
class LayoutConfig:
    type: str
    min_cell: int
    tile_min: int
    tile_max: int


@dataclass
class ScanConfig:
    cache_dir: str
    max_depth: int
    file_extensions: set
    workers: int


@dataclass
class Config:
    """Everything tyler needs: the YAML values, plus the binaries found on PATH.

    `mpv_path` and `ffprobe_path` are never read from the file — the mode entry
    points fill them in with `require_on_path` before any work is done.
    """
    media_paths: list
    renderers: list
    layout: LayoutConfig
    scan: ScanConfig
    mpv_path: str = ""
    ffprobe_path: str = ""


def renderer_for(cfg: Config, item, renderers: dict | None = None):
    """The RendererConfig that handles `item`.

    Entries are tried in config order, so the first renderer that claims an
    extension wins — unless its plugin declines this particular file (§13.4), in
    which case the next entry claiming the extension gets it. `renderers` is the
    dict of instantiated plugins keyed by type; without it only the extension is
    checked.
    """
    ext = os.path.splitext(item.path)[1].lower().lstrip(".")
    for renderer in cfg.renderers:
        if ext not in renderer.file_extensions:
            continue
        plugin = (renderers or {}).get(renderer.type)
        if plugin is None or not hasattr(plugin, "claims") or plugin.claims(item):
            return renderer
    return None


# ---------------------------------------------------------------- plugins
def plugin_names(directory: str) -> list:
    """Module names of the plugins in a directory, sorted.

    Modules starting with `_` are shared helper code (e.g. `renderers/_mpv_base.py`),
    not selectable plugins.
    """
    path = os.path.join(PLUGIN_ROOT, directory)
    if not os.path.isdir(path):
        return []
    return sorted(f[:-3] for f in os.listdir(path)
                  if f.endswith(".py") and not f.startswith("_"))


def plugin_module_name(name: str) -> str:
    """The module a plugin type resolves to: `-` and `_` are interchangeable (§6).

    Identity checks have to use this rather than the spelling in the config —
    `mpv-video` and `mpv_video` are the same plugin.
    """
    return str(name).replace("-", "_")


def load_plugin(directory: str, name: str, classname: str, label: str):
    """Import `<package>/<directory>/<name>.py` and return its `classname` instance.

    Plugin types are file names; `-` and `_` are interchangeable, so `mpv-video`
    resolves to `renderers/mpv_video.py`.
    """
    module_name = plugin_module_name(name)
    try:
        module = importlib.import_module(f"{PLUGIN_PACKAGE}.{directory}.{module_name}")
    except ModuleNotFoundError as e:
        if os.path.isfile(os.path.join(PLUGIN_ROOT, directory, module_name + ".py")):
            raise ConfigError(f"{label} plugin {name!r} cannot be imported: {e}",
                              EXIT_BINARY)
        raise ConfigError(
            f"{label} plugin {name!r} not found (available: "
            f"{', '.join(plugin_names(directory)) or 'none'})",
            EXIT_BINARY,
        )
    cls = getattr(module, classname, None)
    if cls is None:
        raise ConfigError(f"{label} plugin {name!r} does not define class {classname}",
                          EXIT_BINARY)
    return cls()


def declared_split(a: RendererConfig, b: RendererConfig, instances: dict, ext: str) -> bool:
    """True when two renderers *declare* the same extension as shared (§13.3).

    `Renderer.shared_extensions()` is the plugin's own statement that it takes only
    part of an extension and `claims()` decides the rest per file. Config loading
    never calls `claims()` on a synthetic file: a predicate that reads `item.width`
    or its own options would crash the load, or quietly hide a real conflict by
    answering for a file that does not exist.
    """
    def declared(renderer: RendererConfig) -> set:
        plugin = instances.get(plugin_module_name(renderer.type))
        getter = getattr(plugin, "shared_extensions", None) if plugin is not None else None
        if getter is None:
            return set()
        try:
            value = getter() or ()
        except Exception as exc:
            warn(f"renderer {renderer.type!r} shared_extensions() failed: {exc} — "
                "treating the extension as a conflict")
            return set()
        return {str(e).lower().lstrip(".") for e in value}

    return ext in declared(a) and ext in declared(b)


def renderer_options(type_name: str, overrides: dict) -> dict:
    """A renderer's config keys: its defaults, the file's overrides, validated.

    A key the renderer does not declare is warned about and dropped; a value it
    rejects is a config error.
    """
    cls = load_plugin(RENDERERS, type_name, "Renderer", "renderer")
    getter = getattr(cls, "get_default_config", None)
    if getter is None:
        raise ConfigError(
            f"renderer {type_name!r} does not implement get_default_config()",
            EXIT_BINARY,
        )
    try:
        defaults = getter()
    except Exception as e:
        raise ConfigError(f"renderer {type_name!r} get_default_config() failed: {e}",
                         EXIT_BINARY)
    if not isinstance(defaults, dict):
        raise ConfigError(
            f"renderer {type_name!r} get_default_config() must return a mapping",
            EXIT_BINARY,
        )

    options = dict(defaults)
    for key, value in overrides.items():
        if key not in options:
            warn(f"renderer {type_name!r} has no option {key!r} "
                f"(it defines: {', '.join(sorted(options)) or 'none'}) — ignored")
            continue
        options[key] = _ext_set(value, f"renderers[{type_name}].{key}") \
            if key == "file-extensions" else value

    validator = getattr(cls, "validate", None)
    if validator is not None:
        try:
            validator(options)
        except (ValueError, TypeError) as e:
            raise ConfigError(f"renderer {type_name!r}: {e}")
    return options


# ---------------------------------------------------------------- default config file
def default_config_path() -> str:
    """Absolute path of the config used when `--config` is not given."""
    return os.path.abspath(os.path.expanduser(DEFAULT_CONFIG))


def default_config_text() -> str:
    """The scaffold written when no config exists: every key, with defaults taken
    from the renderers actually present in `renderers/`."""
    entries, scan_exts = [], set()
    for name in plugin_names(RENDERERS):
        defaults = renderer_options(name, {})
        lines = [f"  - type: {name.replace('_', '-')}"]
        for key, value in defaults.items():
            if key == "file-extensions":
                exts = sorted(value)
                scan_exts.update(exts)
                lines.append(f"    file-extensions: [{', '.join(exts)}]")
            else:
                option = yaml.safe_dump({key: value}, default_flow_style=False, sort_keys=False)
                lines.extend(f"    {line}" for line in option.splitlines())
        entries.append("\n".join(lines))
    return (
        "# tyler configuration.\n"
        "# Fill in media-paths, or skip the file and name a directory as the second\n"
        "# argument: py tyler.py run C:\\Media\n"
        "# mpv and ffprobe are not config keys: they must be on PATH.\n"
        "media-paths: []\n"
        "\n"
        "# tile renderers to use, at the same time if more than one is listed;\n"
        "# type is the filename in renderers/, its keys come from that renderer.\n"
        "renderers:\n" + "\n".join(entries) + "\n"
        "\n"
        "# currently used tile layout strategy\n"
        "layout:\n"
        f"  type: {DEFAULT_LAYOUT}\n"
        f"  min-cell: {DEFAULT_MIN_CELL}\n"
        f"  tile-min: {DEFAULT_TILE_MIN}\n"
        f"  tile-max: {DEFAULT_TILE_MAX}\n"
        "\n"
        "# scan mode: file-extensions defaults to the union of the renderers'\n"
        "# extensions, so nothing is probed that no renderer can display.\n"
        "scan:\n"
        f"  cache-dir: {DEFAULT_CACHE_DIR}\n"
        f"  max-depth: {DEFAULT_MAX_DEPTH}\n"
        f"  workers: {default_workers()}          # ffprobe processes; capped at the core count\n"
        f"  file-extensions: [{', '.join(sorted(scan_exts))}]\n"
    )


def ensure_default_config() -> tuple[str, bool]:
    """(default config path, was it just created).

    Creates the scaffold when nothing is there; an existing file is never touched,
    so a user's edits are never overwritten. The scaffold is written to a temp file
    in the same directory and published with `os.rename` (which fails rather than
    overwriting on Windows), so a concurrent reader never sees the file exist before
    it is complete.
    """
    path = default_config_path()
    if os.path.isfile(path):
        return path, False
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        text = default_config_text()
        fd, tmp = tempfile.mkstemp(dir=parent or ".", prefix=".tyler-config-",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.rename(tmp, path)
        except FileExistsError:
            # A concurrent creator published first; os.rename did not overwrite it.
            # Keep their file and drop the temp scaffold.
            _unlink_quietly(tmp)
            if os.path.isfile(path):
                return path, False
            raise
        except BaseException:
            _unlink_quietly(tmp)
            raise
    except OSError as e:
        raise ConfigError(f"cannot create the default config at {path}: {e}")
    return path, True


def _unlink_quietly(path: str) -> None:
    """Remove a temp file, ignoring failures: cleanup must not mask the real error."""
    try:
        os.unlink(path)
    except OSError:
        pass


# ---------------------------------------------------------------- parsing
def _as_int(value, key, default):
    """An integer config value, or ConfigError. Floats are rejected, not truncated:
    `workers: 2.9` is exit 2, not 2 (§6c). A quoted integer (`"42"`) is still fine.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"config key {key} must be an integer (got {value!r})")
    if isinstance(value, float):
        # int() would truncate 2.9 to 2, and raises OverflowError on YAML .inf
        raise ConfigError(f"config key {key} must be an integer (got {value!r})")
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"config key {key} must be an integer (got {value!r})")


def _ext_set(value, key):
    if isinstance(value, str):
        raise ConfigError(f"config key {key} must be a list of extensions (got {value!r})")
    if not isinstance(value, (list, tuple)):
        raise ConfigError(
            f"config key {key} must be a list of extensions (got {type(value).__name__})"
        )
    return {str(e).lower().lstrip(".") for e in value if str(e).strip()}


def _missing(data: dict, key: str) -> bool:
    """A required key counts as missing when absent, null, or empty."""
    value = data.get(key)
    return value is None or (isinstance(value, (str, list, dict)) and not value)


def _section(data: dict, name: str, known: tuple) -> dict:
    section = data[name]
    if not isinstance(section, dict):
        raise ConfigError(f"config key {name} must be a mapping (got {type(section).__name__})")
    for key in section:
        if key not in known:
            warn(f"config key {name}.{key} is not a known option "
                f"(known: {', '.join(known)}) — ignored")
    return section


def _renderers(data: dict) -> list:
    entries = data.get("renderers")
    if entries is None:
        # no renderers named: every plugin in renderers/ is in use with its defaults
        entries = [{"type": name} for name in plugin_names(RENDERERS)]
        if not entries:
            raise ConfigError(
                f"config has no renderers and none exist in {RENDERERS}/", EXIT_CONFIG
            )
    if isinstance(entries, dict):
        raise ConfigError(
            "config key renderers must be a list of entries like "
            "{type: mpv-video, file-extensions: [...]}, not a mapping — see docs/tyler-spec.md §6"
        )
    if not isinstance(entries, (list, tuple)):
        raise ConfigError(
            f"config key renderers must be a list (got {type(entries).__name__})"
        )
    if not entries:
        raise ConfigError("config key renderers is empty — list at least one renderer")

    out, plugins = [], {}
    for entry in entries:
        if isinstance(entry, str):
            entry = {"type": entry}
        if not isinstance(entry, dict):
            raise ConfigError(f"renderer entry {entry!r} is not a mapping with a type key")
        type_name = entry.get("type")
        if not type_name:
            raise ConfigError("renderer entry is missing its type key")
        type_name = str(type_name)
        module = plugin_module_name(type_name)
        if any(plugin_module_name(r.type) == module for r in out):
            raise ConfigError(
                f"renderer {type_name!r} is listed twice — one entry per renderer; "
                "put every extension it should claim in that entry "
                "(`mpv-video` and `mpv_video` are the same plugin)"
            )
        options = renderer_options(type_name,
                                   {k: v for k, v in entry.items() if k != "type"})
        if not options.get("file-extensions"):
            raise ConfigError(f"renderer {type_name!r} has no file-extensions")
        entry_config = RendererConfig(type_name, options)
        out.append(entry_config)
        # The instance is kept so the duplicate-extension check can read the
        # renderer's own declaration instead of calling `claims()` on a made-up
        # file (§13.3).
        plugin = load_plugin(RENDERERS, type_name, "Renderer", "renderer")
        plugin.options = options
        plugins[module] = plugin

    claimed = {}
    for index, renderer in enumerate(out):
        for ext in renderer.file_extensions:
            if ext in claimed:
                if not declared_split(out[claimed[ext]], renderer, plugins, ext):
                    warn(f"extension {ext} is claimed by renderers[{claimed[ext]}] "
                        f"and renderers[{index}]; renderers[{claimed[ext]}] wins")
            else:
                claimed[ext] = index
    return out


def _layout(data: dict) -> LayoutConfig:
    raw = data.get("layout", DEFAULT_LAYOUT)
    if isinstance(raw, str):
        return LayoutConfig(raw, DEFAULT_MIN_CELL, DEFAULT_TILE_MIN, DEFAULT_TILE_MAX)
    section = _section(data, "layout", KNOWN_LAYOUT_KEYS)
    layout_type = section.get("type") or DEFAULT_LAYOUT
    return LayoutConfig(
        str(layout_type),
        _as_int(section.get("min-cell"), "layout.min-cell", DEFAULT_MIN_CELL),
        _as_int(section.get("tile-min"), "layout.tile-min", DEFAULT_TILE_MIN),
        _as_int(section.get("tile-max"), "layout.tile-max", DEFAULT_TILE_MAX),
    )


def _media_paths(raw) -> list:
    """The `media-paths` entries, as a non-empty list of path strings (§6).

    A bare scalar would be walked one character at a time and a number raises
    `TypeError` in the list comprehension below, so both are exit 2 here.
    """
    if isinstance(raw, str):
        raise ConfigError(
            "config key media-paths must be a list of paths, not one string — "
            "write it as `media-paths: [<dir>]`"
        )
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(
            f"config key media-paths must be a list (got {type(raw).__name__})"
        )
    if not raw:
        raise ConfigError("config key media-paths is empty — list at least one directory")
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(f"media-paths entry {entry!r} is not a path string")
    return list(raw)


def _scan(data: dict, renderers: list) -> ScanConfig:
    section = {} if "scan" not in data else _section(data, "scan", KNOWN_SCAN_KEYS)
    raw = section.get("file-extensions")
    if raw is None:
        # default: the union of what the renderers can display
        extensions = set().union(*(r.file_extensions for r in renderers)) if renderers else set()
    else:
        extensions = _ext_set(raw, "scan.file-extensions")
    raw_cache_dir = section.get("cache-dir")
    if raw_cache_dir is None or (isinstance(raw_cache_dir, str) and not raw_cache_dir.strip()):
        cache_dir = DEFAULT_CACHE_DIR
    elif not isinstance(raw_cache_dir, str):
        raise ConfigError(
            f"config key scan.cache-dir must be a path string "
            f"(got {type(raw_cache_dir).__name__})"
        )
    else:
        cache_dir = raw_cache_dir
    max_depth = _as_int(section.get("max-depth"), "scan.max-depth", DEFAULT_MAX_DEPTH)
    if max_depth < 0:
        raise ConfigError("config key scan.max-depth must be 0 or greater")
    raw_workers = section.get("workers")
    if raw_workers is None:
        workers = default_workers()
    else:
        workers = _as_int(raw_workers, "scan.workers", default_workers())
        if workers < 1:
            raise ConfigError("config key scan.workers must be 1 or greater")
        workers = resolve_workers(workers, "scan.workers")
    return ScanConfig(resolve_path(cache_dir), max_depth, extensions, workers)


def resolve_path(path: str) -> str:
    """Absolute path for a config path entry (§6).

    `~` expands; a relative entry is resolved against the current working
    directory — wherever tyler was launched from — not against the directory
    holding `tyler.py`, so a relative entry means what the user's shell means.
    """
    p = os.path.normpath(os.path.expanduser(str(path)))
    if os.name == "nt":
        drive, tail = os.path.splitdrive(p)
        rooted = tail.startswith(("\\", "/"))
        drive_relative = len(drive) == 2 and drive[1] == ":" and not rooted
        if drive_relative or (not drive and rooted):
            raise ConfigError(f"config path {path!r} must be fully qualified or relative to the current directory")
    if not os.path.isabs(p):
        p = os.path.abspath(p)
    return p


def load_config(path: str, media_paths: list | None = None) -> Config:
    """Parse the config file.

    `media_paths` replaces the file's `media-paths` when the command line names a
    directory, so a path given as the second argument overrides the config and the
    required-key check is satisfied by it (§4).
    """
    p = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(p):
        raise ConfigError(f"config file not found: {p}")
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigError(f"config file is not valid YAML: {e}")
    except UnicodeDecodeError as e:
        raise ConfigError(f"config file {p} is not valid UTF-8: {e}") from e
    except OSError as e:
        raise ConfigError(f"config file unreadable: {e}")

    if not isinstance(data, dict):
        raise ConfigError(
            f"config file {p} has no top-level mapping; expected keys "
            f"{', '.join(REQUIRED_KEYS)}"
        )

    if media_paths:
        data["media-paths"] = [str(x) for x in media_paths]
    missing = [key for key in REQUIRED_KEYS if _missing(data, key)]
    if missing:
        raise ConfigError(
            f"config is missing required values: {', '.join(missing)} — edit {p}"
        )
    paths = _media_paths(data["media-paths"])

    renderers = _renderers(data)
    cfg = Config(
        media_paths=[resolve_path(x) for x in paths],
        renderers=renderers,
        layout=_layout(data),
        scan=_scan(data, renderers),
    )

    for key, value in data.items():
        if key not in ("media-paths", "renderers", "layout", "scan"):
            warn(f"config key {key} is not a known option — ignored")

    # plugins are validated with the rest of the config, so a bad type is exit 4
    # before either mode touches the filesystem
    load_plugin(LAYOUTS, cfg.layout.type, "Layout", "layout")
    if cfg.layout.min_cell < 1:
        raise ConfigError("config key layout.min-cell must be positive")
    if not 1 <= cfg.layout.tile_min <= 60:
        raise ConfigError(f"config key layout.tile-min must be between 1 and 60 (got {cfg.layout.tile_min})")
    if not 2 <= cfg.layout.tile_max <= 60:
        raise ConfigError(f"config key layout.tile-max must be between 2 and 60 (got {cfg.layout.tile_max})")
    if cfg.layout.tile_min > cfg.layout.tile_max:
        raise ConfigError(
            f"tile-min ({cfg.layout.tile_min}) is greater than tile-max "
            f"({cfg.layout.tile_max})"
        )
    if not cfg.scan.file_extensions:
        raise ConfigError("scan has no file-extensions: nothing can be scanned")
    return cfg


def require_on_path(name: str, purpose: str) -> str:
    """The executable `name` must be on PATH; there is no config key for it.

    Windows cannot CreateProcess a script (e.g. a .py), so the suffix is checked
    here rather than letting Popen raise WinError 193 later.

    A `.com` on PATH is usually a launcher shim: `mpv.com` starts `mpv.exe` as a
    child, so killing the handle tyler holds leaves the real window running. When a
    matching `.exe` exists next to it (or anywhere on PATH), the `.exe` is used
    instead so terminate() reaches the process that owns the window. When no
    matching `.exe` can be resolved at all, that is fatal (exit 4, §6c) rather
    than launching the shim and orphaning its window.
    """
    found = shutil.which(name)
    if not found:
        raise ConfigError(
            f"{name} is not on PATH — {purpose} needs it. "
            f"Install {name} and add its folder to PATH.",
            EXIT_BINARY,
        )
    ext = os.path.splitext(found)[1].lower()
    if ext not in EXECUTABLE_EXTS:
        raise ConfigError(
            f"{name} on PATH is {found}, which Windows cannot run "
            f"(expected {', '.join(sorted(EXECUTABLE_EXTS))})",
            EXIT_BINARY,
        )
    if ext == ".com":
        sibling = os.path.join(os.path.dirname(found), os.path.splitext(found)[0] + ".exe")
        real = sibling if os.path.isfile(sibling) else shutil.which(name + ".exe")
        if real:
            return os.path.abspath(real)
        # Launching the shim would orphan its window: the shim spawns the real
        # player as a separate child, so terminating the handle tyler holds
        # leaves that window on screen (§6c). Refuse instead of launching.
        raise ConfigError(
            f"{name} on PATH is {found}, a launcher shim that starts {name}.exe "
            f"as a separate child process — terminating the handle tyler holds "
            f"would orphan its window. Put {name}.exe next to the shim or earlier "
            f"on PATH (and remove the shim) so tyler runs the real player.",
            EXIT_BINARY,
        )
    return os.path.abspath(found)
