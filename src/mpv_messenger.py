"""mpv-messenger: push a string to display on a live mpv tile (§12f).

Every tile already carries mpv's JSON IPC pipe (§12b), and mpv renders text
sent to it without any subtitle file or extra flag:

- `show-text` draws the string through mpv's OSD layer for a duration
  (default 1000 ms), centred by default. The duration argument is in
  **milliseconds**, not seconds — `push()` converts its seconds to ms.
- `osd-align-x` / `osd-align-y` steer that OSD text: `left`/`top` puts it in
  the tile's top-left corner, `center`/`center` is the centred default.

The messenger's default target is the **topmost, then leftmost** live tile
(smallest `rect.y`, then smallest `rect.x`); `push()` names another tile
explicitly when one is wanted. The run loop uses it for the SPACE relayout
announcement (§12d) and for the timestamp shown after every LEFT/RIGHT seek
(§12e).
"""
from __future__ import annotations


def format_timestamp(seconds) -> str:
    """Human-readable play position: `m:ss`, or `h:mm:ss` past an hour.

    Fractional seconds are dropped (mpv reports `time-pos` as a float);
    minutes and seconds are zero-padded below the hour, hours are not.
    """
    total = int(seconds)
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


class MpvMessenger:
    """Push display text to tiles through their IPC pipes."""

    def __init__(self, dispatch):
        self.dispatch = dispatch

    def primary_id(self):
        """The id of the topmost, then leftmost, live tile, or None.

        Instances without a rect (stubs in tests) sort last, so a run
        without rects falls back to the first instance added.
        """
        live = [inst for inst in self.dispatch.instances.values() if inst.alive()]
        placed = [inst for inst in live if inst.rect is not None]
        if not placed:
            return live[0].id if live else None
        return min(placed, key=lambda inst: (inst.rect.y, inst.rect.x)).id

    def push(self, text: str, alignment: str = "center", duration: float = 1.0,
             tile_id=None) -> bool:
        """Show `text` on one tile; True when mpv accepted the `show-text`.

        `alignment` is `center` (the default OSD position) or `top-left`,
        which sets `osd-align-x`/`osd-align-y` to `left`/`top` for this one
        message and restores `center`/`center` afterwards. `duration` is in
        seconds, converted to the milliseconds `show-text` expects.
        """
        if tile_id is None:
            tile_id = self.primary_id()
        if tile_id is None:
            return False
        if alignment == "top-left":
            self.dispatch.send(tile_id, ("set_property", "osd-align-x", "left"))
            self.dispatch.send(tile_id, ("set_property", "osd-align-y", "top"))
            ok = self.dispatch.send(tile_id, ("show-text", text, int(duration * 1000)))
            self.dispatch.send(tile_id, ("set_property", "osd-align-x", "center"))
            self.dispatch.send(tile_id, ("set_property", "osd-align-y", "center"))
            return ok
        if alignment == "center":
            return self.dispatch.send(tile_id, ("show-text", text, int(duration * 1000)))
        raise ValueError(f"unknown alignment {alignment!r}")

    def show_timestamp(self, tile_id, duration: float = 1.5) -> bool:
        """Show `time-pos / duration` (e.g. `02:32 / 1:30:10`), centred.

        The total (`duration` property) is appended when mpv reports one;
        a tile whose duration is unknown shows just its position.
        """
        pos = self.dispatch.get_property(tile_id, "time-pos")
        if pos is None:
            return False
        total = self.dispatch.get_property(tile_id, "duration")
        text = format_timestamp(pos)
        if total is not None:
            text += f" / {format_timestamp(total)}"
        return self.push(text, tile_id=tile_id, duration=duration)

    def show_timestamps(self, duration: float = 1.5) -> list:
        """Show every seekable tile's current position; returns the ids missed."""
        missed = []
        for instance in list(self.dispatch.instances.values()):
            if not instance.seekable:
                continue
            if not self.show_timestamp(instance.id, duration=duration):
                missed.append(instance.id)
        return missed
