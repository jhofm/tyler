## 4. Command line

```
py tyler.py <mode> [path...] [flags]     mode ∈ {scan, run, setup}
```

| Flag | Mode | Meaning | Default | Invalid value → |
|---|---|---|---|---|
| `path` (positional, repeatable) | both | Media directories (a file entry tiles only that file, never its folder) to scan/run **instead of** the config's `media-paths`; any number may be given, duplicates (case-insensitively) are dropped; `~` expands, each path is made absolute against the current working directory | use the config's `media-paths` | a path does not exist → exit 1 |
| `--config PATH` | both | Config file to use | `~/.tyler/config.yml` (§6a) | missing/unreadable file, or a required key missing/empty → exit 2 |
| `--refresh` | scan | Re-probe every file even when a cache line already exists | off | – |
| `--tile-min N` | run | Lower bound on tile count | config `tile-min` (6) | not an int, or outside 1..60 → exit 1 |
| `--tile-max N` | run | Upper bound on tile count | config `tile-max` (15) | not an int, or outside 2..60 → exit 1 |
| `--seed N` | run | `random.seed(N)` for reproducible layouts | unseeded | not an int → exit 1 |
| `--workers N` | scan, and the implicit scan of `run <path>` | Concurrent ffprobe probes | config `scan.workers` (§6c) | not an int, or < 1 → exit 1 |
| `--dry-run` | run | Print layout and exact command lines, launch nothing, exit 0 | off | – |
| `--remove` | setup | Unregister the folder context-menu entries instead of registering them (§16d) | off | – |
| `--only NAME` | run | Tile only the named renderer type(s); repeatable, `-` and `_` interchangeable (§6) | every renderer in the config | name is not a plugin in `src/renderers/`, or matches none of the config's renderers → exit 1 |
| `--verbose` | both | One line per file / per tile instead of the progress line | off | – |
| `--help` | – | Usage and the flag table above, exit 0 | – | – |

Validation rules, applied in this order:

1. Missing or unknown mode → exit 1.
2. Unknown flag → exit 1. Anything after `--` is treated as a positional argument. Flags and the
   optional `path` arguments may be **intermixed** in either order: `run --config x.yml --dry-run
   C:\Media D:\More` is the same invocation as `run C:\Media D:\More --dry-run`.
   `src/cli.parse_args` uses `argparse.parse_intermixed_args` instead of `parse_args` as
   insurance, not as a bug fix: `parse_args` matched the six orderings tested on CPython 3.15,
   but its positional handling depends on how the tokens are grouped against the options up to
   the next flag, so a path after the flags is not guaranteed across Python versions.
3. A `path` argument that does not exist → exit 1. Unlike a `media-paths` entry in the
   config, a typed path is not skipped with a warning: a typo would silently scan nothing.
4. Flag ranges as per the table → exit 1. A `--workers` value given in the config is capped to
   the core count with a warning (§6c); a command-line value below 1 is an error. An `--only` name
   that is not a plugin in `src/renderers/` → exit 1 naming the available plugins; a name that is a
   plugin but matches none of the config's `renderers` is also exit 1. In `scan` mode `--only` does
   nothing and warns.
5. After defaults are resolved from config: `tile-min > tile-max` → exit 1.

`setup` reads no config and takes no media paths: `--config`, `path` and every scan/run flag
given with it are ignored with a warning (§16) — but only when their values are valid. Rule 4
and argparse validate flag values in every mode before the mode dispatch, so `setup --workers 0`
or `setup --only nobody` is exit 1 (§5) exactly as in scan and run: setup ignores well-formed
flags, never a bad value.

### 4a. What `path` does

The paths replace `media-paths` for that invocation only; every other config key
(renderers, layout, scan) still applies, and the cache file for each directory is
the one §7 names.

- **`scan <path>...`** — walks those directories only, ignoring the config's `media-paths`; a file argument probes only that file, and the cache keeps the rest of its folder (§9b).
- **`run <file>...`** — tiles only the named files: the implicit scan probes exactly those files, and the pool is restricted to them, so `run` on one or more media files never tiles the rest of their folder.
- **`run <path>...`** — creates the default config if `--config` is absent and the default
  does not exist yet (§6b), scans those directories (honouring `--refresh`), then runs on
  them. This is the whole first-run setup in one command:

  ```
  py tyler.py run ~\Downloads\media D:\AnotherMedia
  ```

  Without any `path`, `run` reads only the caches the config's `media-paths` already have;
  it never scans.

  `--only` is validated **before** this implicit scan: a name that matches none of the
  configured renderers is exit 1 (§4 rule 4) without scanning or writing any cache. The
  scan always uses the full config — `--only` narrows only which renderers tile the pool
  (§13).

---

[← Back to tyler-spec.md](../tyler-spec.md)
