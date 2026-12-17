## 8. Cache file format

```
# tyler-cache v1
# root=~\Downloads
"testdir\testfile.mp4","1280x720","16:9","","300"
"poster.png","1920x1080","16:9","0.8",""
```

- Line 1 is the literal comment `# tyler-cache v1`.
- Line 2 is the literal `# root=<absolute top directory>` — **required**, and used by cross-cache lookups (§9d).
- Every other line is a **CSV row with exactly 5 fields**: `relpath,WxH,ratio,weight,duration`, written by `csv.writer` with `QUOTE_ALL` and `\n` line endings. Every field is quoted; a `"` inside a quoted field is doubled. Reading uses `csv.reader`, so a comma, a quote, or a newline inside a relpath round-trips, and older unquoted rows still parse. Leading `#` comment lines are stripped before the CSV parser sees them — `# root=` may legally contain a comma — and any other `#` line reaches `csv.reader` as a one-field row and is dropped as malformed.
- `relpath` — relative to `root`, using `\` separators. `weird, name (1).mp4` is cached normally; it was previously skipped with a warning. A row is malformed — warning, dropped, no entry — if its relpath is empty, absolute (a drive letter or a leading `\`/`/`), `.`, `..`, or anything that normalises to a path starting with `..\`: a relpath has to land **below the root**, because the pool and the cross-cache index both rebuild the absolute path as `root + relpath` (§9d, §10.2).
- `WxH` — **display** pixel dimensions from ffprobe: the coded frame size corrected by `sample_aspect_ratio` and swapped on a ±90° rotation (§9c), e.g. `1280x720`.
- `ratio` — human label only. Let `g = gcd(W, H)`, `a = W//g`, `b = H//g`. If `a <= 32 and b <= 32`, write `a:b`; otherwise write `W/H` as a float rounded to 2 decimals. **Layout code never reads this label**; it uses the float `width/height`.
- `weight` — float in `[0, 1]`. Empty → `0.5`. Unparseable or out of range → `0.5` **with a warning**. A non-default weight is written with `repr` (the shortest decimal that reads back as the same float), so a cached weight round-trips exactly; `0.5` is written empty.
- `duration` — seconds of one play-through, written as `300` or `0.8` (`csv` quoted like every other field), also via `repr` with a trailing `.0` dropped for a whole number — `:g` formatting would have rounded a fractional duration to six significant digits. Empty for a single-frame file (any still, including a one-frame GIF) and for files ffprobe reports without duration. A GIF's duration is the length of **one loop**, since the tile replays it with `--loop-file=inf`. A GIF row whose duration is empty **or `0`** reads as a still: versions before fractional durations stored a loop under one second as `0`, so re-probe those caches with `--refresh`.
- One line per absolute path. Duplicate `relpath`s inside a file: the **first** wins, the rest are dropped with a warning.
- Files are written whole (never appended), so no duplicates can accumulate.

---

[← Back to tyler-spec.md](../tyler-spec.md)
