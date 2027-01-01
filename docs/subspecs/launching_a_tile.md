## 11. Launching a tile

Tiles are launched in order sorted by `(y, x)`. Windows are positioned exactly on their rect, so z-order is irrelevant (no overlaps).

Both mpv renderers share the window flags (`src/renderers/_mpv_base.py`); only the loop flags
and the media arguments differ. `src/renderers/mpv_video.py` (one file per tile):

```
"{mpv}" --no-config --terminal=no --msg-level=all=error --osc=no --cursor-autohide=always \
  --border=no --title-bar=no --window-corners=donotround --show-in-taskbar=no --mute=yes \
  --geometry={w}x{h}+{x}+{y} --title=tyler-{x}x{y} --input-ipc-server=tyler-{pid}-{tile-id} \
  --loop-file=inf --image-display-duration=inf --start={0..90}% "{absolute_media_path}"
```

`src/renderers/mpv_slideshow.py` (one playlist per tile, one argument per slide, the largest
slide first):

```
"{mpv}" --no-config --terminal=no --msg-level=all=error --osc=no --cursor-autohide=always \
  --border=no --title-bar=no --window-corners=donotround --show-in-taskbar=no --mute=yes \
  --geometry={w}x{h}+{x}+{y} --title=tyler-{x}x{y} --input-ipc-server=tyler-{pid}-{tile-id} \
  --loop-playlist=inf --image-display-duration={slide-duration} "{slide 1}" "{slide 2}" ...
```

Flags common to both renderers:

- `--geometry=WxH+x+y` sets window size and position in pixels from the screen top-left. The manual measures the position "from the top-left corner of the screen to the top-left corner of the image being displayed"; with `--border=no` and `--title-bar=no` the image's top-left is the window's top-left, so the rect maps 1:1.
- `--border=no` removes window decorations; `--title-bar=no` removes the title bar (Windows/X11; `--border` takes precedence, so both are given for clarity).
- `--window-corners=donotround` stops Windows from rounding window corners, which would otherwise leave transparent pixels showing the desktop at tile corners.
- `--mute=yes` satisfies "all tiles are muted".
- `--title=tyler-<x>x<y>` is diagnostic only (no title bar is shown). The id is the rect origin rather than a counter, because rects never overlap, so the origin is unique and the renderer needs no extra argument. Title is never an identity: tyler locates windows by process id and names pipes by the registry id (§12d).
`tests/functional/test_window_geometry.py` matches windows by this title.
- `--input-ipc-server=tyler-<pid>-<tile-id>` opens mpv's JSON IPC pipe for the tile, which is how ESC stops it (§12b). `<tile-id>` is the tile's registry id, a fresh pseudorandom string per spawn (§12d). mpv creates the pipe at startup and closes it on exit; the client connects on the first command, so an uninterrupted run opens nothing.

`mpv-video` only:

- `--loop-file=inf` loops the file forever. `--image-display-duration=inf` is a guard: a file reaching this renderer has more than one frame (§13.3), so it never fires in practice, but a config that lists stills for `mpv-video` anyway would otherwise see the tile close after mpv's 5 s default.
- `--start=<0-90>%` seeks each tile to its own randomly drawn offset at load, so neighbouring tiles do not all open on their first frame; the loop stays seamless with `--loop-file=inf`. A seeded run (`--seed`) reproduces the draws, and LEFT/RIGHT (§12e) step the play position from there in 10 % increments.

`mpv-slideshow` only:

- `--loop-playlist=inf` rewinds the playlist forever; `--image-display-duration=<s>` is how long each slide stays up (mpv defines "image" as one video frame and no audio, so every slide in a slideshow is an image and the duration applies to all of them — `claims()` guarantees it, an animated GIF is routed to `mpv-video` instead).
- Positional slide arguments are used when the resulting command line is below the Windows CreateProcess limit. If it is not, the renderer writes `temp_playlist_<pid>_<rect.x>_<rect.y>.m3u` under `scan.cache-dir` and launches mpv with `--playlist=<that file>` instead of the slide list. The file is removed when the mpv instance terminates, when the tile is relaunched after dying, or when the exit-key handler observes that the process has already exited. The playlist is written **inside** `launch()`'s guard, immediately before `Popen`: if either the write or the spawn fails, the guard deletes the playlist (and terminates a child that did start) before re-raising, so a failed launch never leaves an orphan `.m3u` in `scan.cache-dir`.
- `--loop-file` is not used: it loops one entry, not the playlist.

Note: `--panscan=1.0` (crop to fill) is available but **not** used, because the chosen fill mode is strict-match + letterbox.

If `Popen` fails (mpv binary missing or not executable) → exit 4.

---

[← Back to tyler-spec.md](../tyler-spec.md)
