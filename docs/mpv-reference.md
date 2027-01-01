# mpv CLI reference (V1)

Source: the mpv manual, https://mpv.io/manual/master/ — fetched and quoted during spec refinement. Every row below is taken from that text; no flag is invented. If an implementer needs a flag not listed here, re-fetch the manual rather than guess.

Verified present on the target machine: `~\Downloads\mpv\mpv.exe`.

Two renderers use mpv: `mpv-video` (one file per tile) and `mpv-slideshow` (a playlist of
images per tile). Everything in the first table except the loop flags is common to both.

**Multiple positional arguments are a playlist** — `mpv a b c` plays a, then b, then c.
Measured on the target machine with three solid-colour images: `--image-display-duration=1`
finished all three and exited in 4 s, `=2` in 7 s, and `--loop-playlist=inf` on the same
three kept the window open past 12 s. That is how `mpv-slideshow` passes its slides.

## Flags used by tyler V1

| Flag | Exact accepted values | Default | Manual wording (abridged) | Why tyler uses it |
|---|---|---|---|---|
| `--no-config` | flag (no value) | off | "Do not load default configuration or any user files. This prevents loading of both the user-level and system-wide `mpv.conf` and `input.conf` files. Other user files are blocked as well, such as resume playback files and cache files. This option only takes effect when used as a command line flag." | Tiles must behave identically regardless of the user's own mpv config; the manual's own guidance for programmatic use recommends `--no-config`. |
| `--terminal=<yes\|no>` | `yes`, `no` | yes | "`--terminal=no` disables any use of the terminal and stdin/stdout/stderr. This completely silences any message output." | One process per tile: without it, up to 60 children would write to the console and hold stdin. |
| `--msg-level=<module=level,...>` | levels: `no`, `fatal`, `error`, `warn`, `info`, `status`, `v`, `debug`, `trace` (`status` is the default) | status | "Control verbosity directly for each module. The `all` module changes the verbosity of all the modules. The verbosity changes from this option are applied in order from left to right, and each item can override a previous one." | Keeps error diagnostics visible while suppressing status lines. |
| `--osc=<yes\|no>` | `yes`, `no` | yes | "Whether to load the on-screen-controller (default: yes)." | No on-screen controller on a tile-sized window. |
| `--cursor-autohide=<number\|no\|always>` | ms, `no`, `always` | 1000 ms | "Make mouse cursor automatically hide after given number of milliseconds (default: 1000 ms). `no` will disable cursor autohide. `always` means the cursor will stay hidden." | Keeps tiles visually clean. |
| `--border=<yes\|no>` | `yes`, `no` | yes | "Play video with window border and decorations. Since this is on by default, use `--no-border` to disable the standard window decorations." | The spec requires no visible borders between tiles. |
| `--title-bar=<yes\|no>` | `yes`, `no` | yes | "(Windows and X11 only) Play video with the window title bar. Since this is on by default, use `--title-bar=no` to hide the title bar. The `--border` option takes precedence." | Removes the title bar so the tile occupies exactly its rect. |
| `--window-corners=<default\|donotround\|round\|roundsmall>` | those four | `default` | "(Windows only) Set the preference for window corner rounding." (`donotround`: "Never round window corners") | Rounded corners leave transparent pixels that show the desktop through tile corners. |
| `--show-in-taskbar=<yes\|no>` | `yes`, `no` | yes | "(Windows and X11 only) Show mpv in the taskbar (default: yes). If set to no, mpv will no longer appear in taskbars and tasklists in supported window managers, and may be excluded from Alt+Tab window switching." | Do not clutter the taskbar with one entry per tile. |
| `--geometry=<[W[xH]][+-x+-y][/WS]>` | px or `%` values; also `x:y` form | – | "Adjust the initial window position or size. `W` and `H` set the window size in pixels. `x` and `y` set the window position, measured in pixels from the top-left corner of the screen to the top-left corner of the image being displayed. … The coordinates are relative to the screen given with `--screen` for the video output drivers that fully support `--screen`." | Places each tile exactly on its computed rect: `--geometry={w}x{h}+{x}+{y}`. A relayout tile first launches at the staging corner `+32767+32767` (§12d): mpv clamps the coordinates to the Windows limit (measured: a rect at `+100000` lands at `32767`), so the window is created off any real desktop until the reveal move puts it on its rect. |
| `--loop-file=<N\|inf\|no>` | int, `inf`, `no` | no | "Loop a single file N times. `inf` means forever, `no` means normal playback. For compatibility, `--loop-file` and `--loop-file=yes` are also accepted, and are the same as `--loop-file=inf`." | `mpv-video` tiles loop forever. |
| `--loop-playlist=<N\|inf\|no>` | int, `inf`, `no` | no | "Loop the whole playlist N times. `inf` means forever, `no` means normal playback. `--loop` and `--loop=yes` mean the same as `--loop-playlist=inf` for backwards compatibility." | `mpv-slideshow` tiles replay their slide list forever. |
| `--image-display-duration=<seconds\|inf>` | seconds, `inf` | 5 | "If the current file is an image, play the image for the given amount of seconds (default: 5). `inf` means the file is kept open forever (until the user stops playback manually). … This affects image files, which are defined as having only 1 video frame and no audio." | `mpv-slideshow` sets it to `slide-duration` (default 1 s). `mpv-video` passes `inf` as a guard: a file reaching it has more than one frame, but a config that lists stills there anyway would otherwise close the tile after mpv's 5 s default. Measured on the target machine: a **single-frame** GIF is an image — `--image-display-duration=2` exited in 3.27 s and `=6` in 6.64 s (≈1.4 s is window teardown), so `mpv-slideshow` times GIF slides with it; an **animated** GIF is video — a 1.2 s GIF exited in 1.8 s with no loop flag and stayed open past 6 s with `--loop-file=inf`, so it is covered by the loop flag instead. |
| `--mute=<yes\|no>` | `yes`, `no` | no | "Set startup audio mute status (default: no)." | Every tile is muted in V1. |
| `--start=<time\|percentage>` | seconds, `NN%`, `-NN%`, `SS:MM` | 0 | "Seek to this position when the file is loaded. … A percentage is relative to the total duration … Negative percentages are relative to the end of the file." | Each tile starts at its own randomly drawn offset in [0, 90] % (`--start=<0-90>%`), so neighbouring tiles are not all showing their opening frames (§11); with `--loop-file=inf` the loop stays seamless. |
| `--title=<string>` | any string | – | "Set the window title. This is used for the video window, and if possible, also sets the audio stream title. Properties are expanded." | Diagnostic label per tile (`tyler-<id>`); invisible since the title bar is hidden. |
| `--input-ipc-server=<path>` | path or pipe name | – | "Enable the IPC support and create the listening socket at the given path. … On Windows, named pipes are used, so the path refers to the pipe namespace." | Gives every tile a control channel, which is how ESC stops it (§12b). Measured: mpv 0.35.0 created the pipe at startup and closed it on exit; a client connecting to `\\.\pipe\tyler-<pid>-<x>x<y>` before mpv has created it gets `FileNotFoundError`, so the connection is lazy. |

## Flags deliberately **not** used in V1

| Flag | Manual wording (abridged) | Why not |
|---|---|---|
| `--panscan=<0.0-1.0>` | "Enables pan-and-scan functionality (cropping the sides of e.g. a 16:9 video to make it fit a 4:3 display without black bands). The range controls how much of the image is cropped. May not work with all video output drivers." "This option has no effect if `--video-unscaled` option is used." | V1 fill mode is strict aspect match + letterbox, not crop-to-fill. Kept as the documented V2 alternative. |
| `--fullscreen`, `--fs` | "Fullscreen playback." | Tiles are sized and positioned windows, not fullscreen. |
| `--keep-open=<yes\|no\|always>` | "Do not unload the current file when playing or seeking beyond the end of the file … Instead, pause the player." | `--loop-file=inf` already prevents EOF. |
| `--autofit=<[W[xH]]>` | "Set the initial window size to a maximum size specified by `WxH`, without changing the window's aspect ratio." | Window size must be the tile rect, not the media's natural size. |
| `--window-scale=<factor>` | "Resize the video window to a multiple (or fraction) of the video size." | Same reason: size is fixed by the layout. |
| `--idle=<no\|yes\|once>` | "Makes mpv wait idly instead of quitting when there is no file to play. Default: `no`." | Every tile always has a file. |
| `--force-window=<yes\|no\|immediate>` | "Create a video output window even if there is no video. … Currently, the window always has the size 960x540, and is subject to `--geometry`, `--autofit`, and similar options." | Not needed; a file is always given. |
| `--screen=<default\|0-32>` | "In multi-monitor configurations … this option tells mpv which screen to display the video on." | V1 targets the primary monitor only. |
| `--playlist=<filename>` | "Play files according to a playlist file. Supports some common formats. If no format is detected, it will be treated as list of files, separated by newline characters." | Used only when a slideshow's positional slide list would exceed Windows' command-line limit; tyler writes the file under `scan.cache-dir` and deletes it when the tile exits. |
| `--volume=<value>` | "Set the startup volume. 0 means silence, 100 means no volume reduction or amplification." | V1 is muted; `--volume` is the V3 selective-unmute lever. |
| `--wid=<ID\|-1>` | "This tells mpv to attach to an existing window. … mpv will scale the video to the size of this window, and will add black bars to compensate if the aspect ratio of the video is different." | tyler spawns its own windows; embedding into a host window is not the V1 model. |
| `--background=<none\|color\|tiles>` | "If the frame has an alpha component, decide what kind of background, if any, to blend it with. This does nothing if there is no alpha component." | Letterbox bands are drawn black by default; only relevant for alpha-bearing media. |
| `--video-unscaled=<no\|yes\|downscale-big>` | "Disable scaling of the video. If the window is larger than the video, black bars are added. Otherwise, the video is cropped, unless the option is set to `downscale-big`, in which case the video is fit to window. This option disables the effect of `--panscan`." | V1 scales media to the tile; unscaled tiles would not fill the rect. |
| `--term-status-msg=<string>` | "Print out a custom string during playback instead of the standard status line. Expands properties." | Only candidate as an ffprobe-free dimension probe (§14.3); not used. |

## The IPC channel (`--input-ipc-server`)

Commands are one JSON object per line on the pipe; mpv answers on the same handle,
interleaved with its own `{"event": …}` notifications, so a reply is identified by the
`request_id` echoed back. Measured: a second client can connect while the first still
holds the pipe — the functional suite reads `percent-pos` this way while tyler keeps a
tile's pipe open. Measured with a looping video tile (mpv 0.35.0):

| Sent | Reply | Effect |
|---|---|---|
| `{"command":["client_name"]}` | `{"data":"mpv","error":"success"}` | nothing |
| `{"command":["get_property"],"name":"idle"}` | `{"data":false,"error":"success"}` | nothing |
| `{"command":["keypress","ESC"]}` | `{"data":true,"error":"success"}` | no effect — ESC is bound to nothing by default |
| `{"command":["quit"]}` | `{"error":"success"}` then `{"event":"player-exit","code":0}` | tile exits, code **0**, in ~0.5 s |
| `{"command":["seek",-10,"relative-percent"]}` | `{"data":null,"error":"success"}` | steps the play position 10 % of the duration backward from where it is (§12e; `relative-percent` and `absolute-percent` both work). The target snaps back to the previous keyframe (floor): with the fixture encoder's default GOP — a single keyframe at 0 in every multi-second file — every seek landed at 0, so the fixtures now encode with `-g 2` (a keyframe every two frames), and a -10 % step then landed within 3 % of target. Measured with mpv 0.42. |
| `{"command":["get_property"],"name":"time-pos"}` | `{"data":83.2,"error":"success"}` | reads the play position in seconds; the messenger (§12f) shows it after a seek. |
| `{"command":["show-text","hi",3000]}` | `{"error":"success"}` | draws `hi` through the OSD layer for 3000 ms (duration in **milliseconds**, default 1000), centred by default; `osd-align-x`/`osd-align-y` set first steer it (e.g. `left`/`top` for the top-left corner, §12f). |
| `{"command":["set_property"],"name":"osd-align-x","left"}` | `{"error":"success"}` | steers OSD text: `left`/`center`/`right` for x, `top`/`center`/`bottom` for y. |

`quit` and `proc.terminate()` are distinguishable by exit code: quit gives 0, terminate
gives 1. That is what `tests/functional/test_exit_key.py` asserts to prove the tiles were
stopped by command rather than by killing them. A tile launched with `--loop-file=inf`
never reaches EOF, so quit is the only clean way to end it.

## ffprobe probe command (core, not a renderer flag)

```
ffprobe -v error -print_format json -show_format -show_streams "<absolute path>"
```

- width/height: first entry of `streams` that has both keys.
- duration: `format.duration`, else that stream's `duration`, kept fractional (a GIF loop is often under a second). When the stream reports `nb_frames` of 1, tyler records **no** duration: a single-frame GIF still carries a frame-delay duration (measured 0.1 s for one frame), and treating that as a playtime would send it to the looping video renderer (§13.3 of the spec).
- `-v error` suppresses all non-error ffprobe output so JSON is the only stdout.
