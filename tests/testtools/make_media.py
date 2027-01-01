"""Regenerate the test fixtures in tests/testmedia/."""
import os
import shutil
import struct
import subprocess
import sys
import zlib

base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "testmedia")
os.makedirs(os.path.join(base, "sub"), exist_ok=True)


def png(path, w, h, rgb):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, data):
        return (struct.pack(">I", len(data)) + t + data
                + struct.pack(">I", zlib.crc32(t + data) & 0xffffffff))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


png(os.path.join(base, "1920x1080_a.png"), 1920, 1080, (200, 30, 30))
png(os.path.join(base, "1280x720_b.png"), 1280, 720, (30, 120, 200))
png(os.path.join(base, "800x600_c.png"), 800, 600, (60, 180, 90))
png(os.path.join(base, "1000x1000_d.png"), 1000, 1000, (240, 200, 40))
png(os.path.join(base, "2560x1080_e.png"), 2560, 1080, (90, 60, 180))
png(os.path.join(base, "720x1280_f.png"), 720, 1280, (20, 160, 160))
png(os.path.join(base, "1600x1200_g.png"), 1600, 1200, (180, 120, 60))
# deliberately unreadable: ffprobe must fail on it so the "no dimensions" path is
# exercised
with open(os.path.join(base, "broken.png"), "wb") as f:
    f.write(b"\x89PNG\r\n\x1a\n" + b"not a real image")
png(os.path.join(base, "900x900_comma,corner.png"), 900, 900, (110, 110, 110))
png(os.path.join(base, "sub", "640x360_h.png"), 640, 360, (200, 200, 200))
# more 16:9 images so the slideshow group is big enough to be chunked by max-images
png(os.path.join(base, "1760x990_i.png"), 1760, 990, (120, 90, 210))
png(os.path.join(base, "1024x576_j.png"), 1024, 576, (70, 150, 130))
# 1919x1076 is 0.21 % off 16:9: joins the 16:9 slideshow group.
png(os.path.join(base, "1919x1076_k.png"), 1919, 1076, (150, 60, 90))
# 1.9:1 is 6.7 % off 16:9: a group of its own.
png(os.path.join(base, "1900x1000_l.png"), 1900, 1000, (60, 120, 200))


def gif(path, w, h, rgb, frames=1):
    """A GIF. `frames=1` is a still to mpv; more than one frame is a loop."""
    if shutil.which("ffmpeg") is None:
        return
    colour = "#{:02x}{:02x}{:02x}".format(*rgb)
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"color=c={colour}:s={w}x{h}:d=2", "-frames:v", str(frames), path],
                   check=True)


gif(os.path.join(base, "640x480_m.gif"), 640, 480, (230, 190, 60))          # still
gif(os.path.join(base, "640x480_n.gif"), 640, 480, (230, 190, 60), 20)      # 0.8 s loop
gif(os.path.join(base, "1280x720_n.gif"), 1280, 720, (30, 120, 200), 25)    # 1.0 s loop
for name in ("extra.jpg", "has,comma.png", "notes.txt"):     # text fixtures, LF
    with open(os.path.join(base, name), "w", newline="\n") as f:
        f.write("x" if name != "notes.txt" else "not media\n")

def mp4(path, w, h, rgb, seconds):
    """Solid-colour video, so pixel checks still work on a moving tile.

    `-g 2` keeps a keyframe at most every two frames: the default GOP leaves a
    multi-second file a single keyframe at 0, and every IPC seek then snaps back
    to it (§12e), which would make the seek keys' 10 % steps unmeasurable.
    """
    if shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg must on PATH to generate the required MP4 test fixtures")
    colour = "#{:02x}{:02x}{:02x}".format(*rgb)
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"color=c={colour}:s={w}x{h}:d={seconds}",
                    "-t", str(seconds), "-g", "2", path], check=True)

# mpv-video claims video only, so every aspect ratio the geometry checks need has to
# exist as a video, not just as an image.
mp4(os.path.join(base, "640x360_v.mp4"), 640, 360, (255, 0, 0), 2)
mp4(os.path.join(base, "1280x720_w.mp4"), 1280, 720, (0, 0, 255), 3)
mp4(os.path.join(base, "1920x1080_v.mp4"), 1920, 1080, (200, 30, 30), 6)
mp4(os.path.join(base, "1600x1200_v.mp4"), 1600, 1200, (180, 120, 60), 5)
mp4(os.path.join(base, "1000x1000_v.mp4"), 1000, 1000, (240, 200, 40), 4)
mp4(os.path.join(base, "2560x1080_v.mp4"), 2560, 1080, (90, 60, 180), 8)
mp4(os.path.join(base, "720x1280_v.mp4"), 720, 1280, (20, 160, 160), 4)
mp4(os.path.join(base, "800x600_v.mp4"), 800, 600, (60, 180, 90), 3)
mp4(os.path.join(base, "sub", "640x360_i.mp4"), 640, 360, (200, 200, 200), 2)
print("media written to", base)
