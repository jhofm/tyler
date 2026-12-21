"""mpv-slideshow renderer plugin (docs/tyler-spec.md §13.2).

`type` in the config is this filename (`mpv-slideshow` -> `renderers/mpv_slideshow.py`).
Every flag used here has a row in docs/mpv-reference.md.

Still images are too short-lived to be a tile each, so this renderer groups images
that share an aspect ratio into one tile whose playlist cycles through the group.
A tile's rect is fixed, so every slide in it must have the same aspect ratio —
otherwise mpv letterboxes some slides and the tile looks uneven.
"""
import math

from ._mpv_base import MpvRenderer
from src.config import warn

# Still-image extensions mpv decodes (verified with the installed ffmpeg/ffprobe).
# GIF is shared with the video renderer: only a single-frame GIF is a slide here,
# an animated one plays its own duration and belongs to a looping tile (§13.3).
IMAGE_EXTS = ["png", "jpg", "jpeg", "bmp", "gif", "webp", "tif", "tiff"]

# Slides in one slideshow may differ in aspect ratio by at most this fraction of
# the group's anchor ratio. 1 % is below pack's 2 % ratio-deviation budget, so a
# group still packs to a rect every slide fills.
RATIO_TOLERANCE = 0.01

DEFAULTS = {
    "file-extensions": IMAGE_EXTS,
    "slide-duration": 1.0,   # seconds each slide is shown
    "min-images": 1,         # a ratio group smaller than this is not tiled
    "max-images": 100,       # ceiling per playlist; argv splitting handles long paths
}


class Renderer(MpvRenderer):
    @staticmethod
    def get_default_config() -> dict:
        return dict(DEFAULTS)

    def validate(self, options: dict) -> None:
        duration = options["slide-duration"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError(f"slide-duration must be a number (got {duration!r})")
        try:
            finite = math.isfinite(duration)
        except OverflowError:
            raise ValueError("slide-duration must be a finite number greater than 0") from None
        if not finite or duration <= 0:
            # `slide-duration: .inf` reaches mpv as --image-display-duration=inf,
            # which holds the first slide forever instead of cycling the playlist;
            # .nan makes mpv stop the tile immediately.
            raise ValueError(
                f"slide-duration must be a finite number greater than 0 (got {duration})"
            )

        for key in ("min-images", "max-images"):
            value = options[key]
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{key} must be an integer (got {value!r})")
            if value < 1:
                raise ValueError(f"{key} must be 1 or greater (got {value})")
        if options["min-images"] > options["max-images"]:
            raise ValueError(
                f"min-images ({options['min-images']}) is greater than "
                f"max-images ({options['max-images']})"
            )
        # max-images is a playlist-size limit, not a command-line limit. The base
        # renderer measures the actual argv and writes a temp playlist file when
        # it would exceed Windows' CreateProcess limit (§13.2).

    def shared_extensions(self) -> set:
        """GIF is split by frame count with the video renderer (§13.3)."""
        return {"gif"}

    def claims(self, item) -> bool:
        """A slide must be a still: mpv times an animated GIF by its own length,
        not by `slide-duration`, so animated GIFs go to the video renderer (§13.3)."""
        if item.path.lower().endswith(".gif"):
            return not item.duration
        return True

    def group(self, items: list) -> list:
        """Split claimed images into slideshow groups (spec §13.2).

        Sorted by ratio, so a group is a contiguous run of near-identical ratios;
        each run is then cut into chunks of at most `max-images`. A run shorter
        than `min-images` is dropped with a warning.
        """
        minimum = self.options["min-images"]
        maximum = self.options["max-images"]

        ordered = sorted(items, key=lambda item: (item.width / item.height, item.path))
        runs, run, anchor = [], [], None
        for item in ordered:
            ratio = item.width / item.height
            if run and ratio > anchor * (1 + RATIO_TOLERANCE):
                runs.append(run)
                run, anchor = [item], ratio
            else:
                run.append(item)
                if anchor is None:
                    anchor = ratio
        if run:
            runs.append(run)

        groups = []
        for run in runs:
            if len(run) < minimum:
                names = ", ".join(item.path for item in run)
                warn(f"mpv-slideshow needs at least {minimum} image(s) per slideshow, "
                    f"this ratio group has {len(run)}: {names}")
                continue
            for start in range(0, len(run), maximum):
                groups.append(run[start:start + maximum])
        return groups

    def extra_flags(self) -> list:
        return [
            # The playlist is the slideshow; loop the whole thing forever.
            "--loop-playlist=inf",
            f"--image-display-duration={self.options['slide-duration']}",
        ]
