"""Unit suite: the mpv-messenger (docs/tyler-spec.md §12f).

No media, no mpv: tiles are stub IPC pipes behind a KeyDispatch, so the
messenger's target selection, alignments and timestamp formatting are
checked without a real player. `show-text` replies `{"error": "success"}`
like mpv's quit does; `get_property` replies carry `data`.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.exit_hook import KeyDispatch
from src.media import Rect
from src.mpv_messenger import MpvMessenger, format_timestamp


class Handle:
    """A process stand-in: `poll()` returns None while alive."""

    def __init__(self, alive=True):
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


class StubIpc:
    """A pipe stand-in: records commands; `data` answers get_property.

    `data` may be a plain value (same answer for every property) or a
    `{name: value}` map, so `time-pos` and `duration` can differ.
    """

    def __init__(self, data=None):
        self.sent = []
        self.data = data

    def send(self, command):
        self.sent.append(tuple(command))
        if command[0] == "get_property":
            if isinstance(self.data, dict):
                return {"data": self.data.get(command[1]), "error": "success"}
            return {"data": self.data, "error": "success"}
        return {"error": "success"}

    def close(self):
        pass


def terminate(handle):
    handle.alive = False


def make_dispatch(ipcs, rects, seekable=None):
    dispatch = KeyDispatch()
    for i, (ipc, rect) in enumerate(zip(ipcs, rects), 1):
        dispatch.add_instance(i, Handle(), terminate, f"tile {i}", ipc,
                              seekable=bool(seekable and seekable[i - 1]),
                              rect=rect)
    return dispatch


class TestFormatTimestamp(unittest.TestCase):
    def test_minutes_and_seconds(self):
        self.assertEqual(format_timestamp(0), "0:00")
        self.assertEqual(format_timestamp(5), "0:05")
        self.assertEqual(format_timestamp(83), "1:23")
        self.assertEqual(format_timestamp(599.9), "9:59")

    def test_hours(self):
        self.assertEqual(format_timestamp(3600), "1:00:00")
        self.assertEqual(format_timestamp(3723), "1:02:03")


class TestPrimary(unittest.TestCase):
    def test_topmost_then_leftmost(self):
        dispatch = make_dispatch(
            [StubIpc(), StubIpc(), StubIpc()],
            [Rect(500, 0, 100, 100), Rect(0, 200, 100, 100), Rect(0, 0, 100, 100)])
        self.assertEqual(MpvMessenger(dispatch).primary_id(), 3)

    def test_topmost_wins_over_leftmost(self):
        dispatch = make_dispatch(
            [StubIpc(), StubIpc()],
            [Rect(0, 100, 100, 100), Rect(500, 0, 100, 100)])
        self.assertEqual(MpvMessenger(dispatch).primary_id(), 2)


class TestPush(unittest.TestCase):
    def setUp(self):
        self.ipcs = [StubIpc(), StubIpc()]
        self.dispatch = make_dispatch(self.ipcs,
                                      [Rect(0, 0, 100, 100), Rect(200, 0, 100, 100)])
        self.messenger = MpvMessenger(self.dispatch)

    def test_centered_defaults_to_primary(self):
        self.assertTrue(self.messenger.push("hello"))
        self.assertEqual(self.ipcs[0].sent, [("show-text", "hello", 1000)])
        self.assertEqual(self.ipcs[1].sent, [])

    def test_top_left_sets_osd_position_first(self):
        self.assertTrue(self.messenger.push("hi", alignment="top-left", duration=3.0))
        self.assertEqual(self.ipcs[0].sent, [
            ("set_property", "osd-align-x", "left"),
            ("set_property", "osd-align-y", "top"),
            ("show-text", "hi", 3000),
            ("set_property", "osd-align-x", "center"),
            ("set_property", "osd-align-y", "center"),
        ])

    def test_explicit_tile(self):
        self.assertTrue(self.messenger.push("hi", tile_id=2))
        self.assertEqual(self.ipcs[0].sent, [])
        self.assertEqual(self.ipcs[1].sent, [("show-text", "hi", 1000)])

    def test_unknown_alignment(self):
        with self.assertRaises(ValueError):
            self.messenger.push("hi", alignment="diagonal")


class TestShowTimestamp(unittest.TestCase):
    def test_shows_position_over_total(self):
        dispatch = make_dispatch(
            [StubIpc(data={"time-pos": 152.0, "duration": 5410.0})],
            [Rect(0, 0, 100, 100)], seekable=[True])
        self.assertTrue(MpvMessenger(dispatch).show_timestamp(1))
        self.assertEqual(dispatch.instances[1].ipc.sent,
                         [("get_property", "time-pos"),
                          ("get_property", "duration"),
                          ("show-text", "2:32 / 1:30:10", 1500)])

    def test_shows_position_without_duration(self):
        dispatch = make_dispatch([StubIpc(data={"time-pos": 83.2})],
                                 [Rect(0, 0, 100, 100)], seekable=[True])
        self.assertTrue(MpvMessenger(dispatch).show_timestamp(1))
        self.assertEqual(dispatch.instances[1].ipc.sent,
                         [("get_property", "time-pos"),
                          ("get_property", "duration"),
                          ("show-text", "1:23", 1500)])

    def test_show_timestamps_only_seekable(self):
        ipcs = [StubIpc(data={"time-pos": 5, "duration": 3700}),
                StubIpc(data=3700)]
        dispatch = make_dispatch(ipcs, [Rect(0, 0, 100, 100), Rect(200, 0, 100, 100)],
                                 seekable=[True, False])
        self.assertEqual(MpvMessenger(dispatch).show_timestamps(), [])
        self.assertEqual(ipcs[0].sent, [("get_property", "time-pos"),
                                        ("get_property", "duration"),
                                        ("show-text", "0:05 / 1:01:40", 1500)])
        self.assertEqual(ipcs[1].sent, [])


if __name__ == "__main__":
    unittest.main()
