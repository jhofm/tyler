"""mpv-video renderer plugin (docs/tyler-spec.md §13).

`type` in the config is this filename (`mpv-video` -> `renderers/mpv_video.py`).
Every flag used here has a row in docs/mpv-reference.md.

Video only: a tile that mixes a still image with a multi-minute looping video
never reaches the image, so images belong to a slideshow renderer.
"""
import random

from ._mpv_base import MpvRenderer

# Video container/codec extensions mpv can decode (verified with the installed
# ffmpeg/ffprobe on the target machine). GIF is shared with the slideshow renderer:
# only an animated one is video to mpv, and `claims()` is what separates them.
VIDEO_EXTS = ["mp4", "m4v", "mkv", "mov", "avi", "webm", "mpg", "mpeg",
              "mts", "m2ts", "ts", "ogv", "wmv", "flv", "gif"]


class Renderer(MpvRenderer):
    # §12e: LEFT/RIGHT step this tile's play position over the pipe, so the
    # dispatch layer addresses these tiles and skips slideshow tiles (which have
    # no single position to step through). The renderer contract's optional
    # attribute; MpvRenderer plugins without it are not seekable.
    seekable = True

    @staticmethod
    def get_default_config() -> dict:
        return {"file-extensions": VIDEO_EXTS}

    def shared_extensions(self) -> set:
        """GIF is split by frame count with the slideshow renderer (§13.3)."""
        return {"gif"}

    def claims(self, item) -> bool:
        """mpv decodes a GIF as video only when it has more than one frame.

        The scan records an animated GIF's loop length as its duration and leaves a
        single-frame GIF's duration empty (§9c, §13.3), so an empty duration means
        "still": it belongs to a slideshow, not to a looping video tile.
        """
        if item.path.lower().endswith(".gif"):
            return bool(item.duration)
        return True

    def extra_flags(self) -> list:
        return [
            "--loop-file=inf",
            # Guard only: this renderer claims video extensions, so mpv never
            # treats the file as an image. A config that claims stills anyway
            # would otherwise close the tile after mpv's 5 s default.
            "--image-display-duration=inf",
            # Neighbouring tiles should not all open on their first frame: every
            # tile draws its own start offset in [0, 90] %. `command()` runs once
            # per tile (§11), so each tile gets its own draw, and a seeded run
            # reproduces them - `run` seeds the RNG before it draws anything.
            # LEFT/RIGHT (§12e) step the play position from here.
            f"--start={random.randint(0, 90)}%",
        ]
