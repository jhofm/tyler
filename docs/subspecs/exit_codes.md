## 5. Exit codes

| Code | Condition |
|---|---|
| 0 | success |
| 1 | CLI/argument error: unknown flag, bad mode, bad `--tile-min`/`--tile-max`/`--seed`/`--workers` value, `--only` naming an unknown renderer or one the config does not use, `tile-min > tile-max`, or a `path` argument that does not exist |
| 2 | config file missing, unreadable, not valid UTF-8, not valid YAML, has no top-level mapping, or `media-paths` is missing/empty; `layout.tile-min`/`layout.tile-max` out of range (§6); the default config file cannot be created (§6b) |
| 3 | nothing to work with: scan found no supported files; run found no usable cache entries or no cache lines parsed; a cache had no `# root=` header or a root that does not match its configured media directory; renderer grouping produced no tile at all (e.g. every ratio group is smaller than a renderer's `min-images`); work area degenerate (`W < 2` or `H < 2`); `n > W * H` so no layout can exist; the layout plugin returned fewer than `n` rects or degenerate geometry; setup found a verb named `tyler` it did not create and refused to overwrite it (§16c) |
| 4 | the binary the mode needs is not on PATH (`ffprobe` for `scan`, `mpv` for `run`), `pyyaml` not installed, or a renderer/layout plugin module or its class not found |
| 5 | runtime failure: renderer relaunch budget exhausted (100 failures) or a tile died with no unused pool item left; setup could not write or delete its registry key (§16), or tyler.py is not where setup expects it |

The flag table and this table must agree: `--tile-min 20` → exit 1, `--config missing.yml` → exit 2, `scan` with no `ffprobe` on PATH → exit 4, `run` with no `mpv` on PATH → exit 4.

`--remove` on a target that was never registered is success (0), not an error (§16d). `Ctrl+C` is not an error: `tyler.py` exits 0 whether it lands during scan, during `--dry-run`, or while tiles are running.

---

[← Back to tyler-spec.md](../tyler-spec.md)
