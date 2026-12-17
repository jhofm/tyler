"""Unit tests for the thread-safe tile registry (src/tiles.py).

The registry is pure Python - no Win32, no mpv - so everything here runs on
any machine. The concurrency cases hammer one registry from several threads
while a reader watches: without the lock they would trip 'dictionary changed
size during iteration', lose updates, or let two registrations claim one id.
"""
import dataclasses
import os
import string
import sys
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.tiles import (DEFAULT_TILE_ID_LENGTH, IllegalTransition, PidInUse,
                       TileExists, TileRegistry, TileState, UnknownTile,
                       new_tile_id)


class FakeProc:
    """Stands in for subprocess.Popen - the registry only reads `.pid`."""

    def __init__(self, pid):
        self.pid = pid


class TestNewTileId(unittest.TestCase):
    def test_format_and_length(self):
        alphabet = string.ascii_lowercase + string.digits
        tid = new_tile_id()
        self.assertEqual(len(tid), DEFAULT_TILE_ID_LENGTH)
        self.assertTrue(all(c in alphabet for c in tid), tid)
        self.assertEqual(len(new_tile_id(12)), 12)

    def test_unique_over_many_draws(self):
        drawn = [new_tile_id() for _ in range(5000)]
        self.assertEqual(len(set(drawn)), 5000)


class TestRegister(unittest.TestCase):
    def test_generated_entry_starts_spawning(self):
        reg = TileRegistry()
        tid = reg.register()
        tile = reg.get(tid)
        self.assertEqual(tile.id, tid)
        self.assertIs(tile.state, TileState.SPAWNING)
        self.assertIsNone(tile.pid)
        self.assertIsNone(tile.proc)
        self.assertIsNone(tile.hwnd)
        self.assertIsNone(tile.ipc)
        self.assertIn(tid, reg)
        self.assertEqual(len(reg), 1)

    def test_explicit_id_used_verbatim(self):
        reg = TileRegistry()
        self.assertEqual(reg.register("abc123"), "abc123")
        self.assertIn("abc123", reg)

    def test_duplicate_explicit_id_raises(self):
        reg = TileRegistry()
        reg.register("dup")
        with self.assertRaises(TileExists):
            reg.register("dup")
        reg.retire("dup")
        self.assertEqual(reg.register("dup"), "dup")  # absence frees the id

    def test_generated_id_retries_past_a_collision(self):
        reg = TileRegistry()
        reg.register("taken")
        # Two drawn ids collide with the live tile, the third does not.
        with mock.patch("src.tiles.new_tile_id",
                        side_effect=["taken", "taken", "fresh"]):
            self.assertEqual(reg.register(), "fresh")
        self.assertEqual(len(reg), 2)


class TestStateMachine(unittest.TestCase):
    def test_happy_path_transitions(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.attach_process(tid, FakeProc(4242))
        tile = reg.get(tid)
        self.assertIs(tile.state, TileState.RUNNING)
        self.assertEqual(tile.pid, 4242)
        self.assertIsNotNone(tile.proc)
        reg.mark_stopping(tid)
        self.assertIs(reg.get(tid).state, TileState.STOPPING)
        reg.retire(tid)
        self.assertNotIn(tid, reg)
        with self.assertRaises(UnknownTile):
            reg.get(tid)

    def test_attach_process_rejects_non_spawning(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.attach_process(tid, FakeProc(1))
        with self.assertRaises(IllegalTransition):
            reg.attach_process(tid, FakeProc(2))
        other = reg.register()
        reg.mark_stopping(other)
        with self.assertRaises(IllegalTransition):
            reg.attach_process(other, FakeProc(3))

    def test_mark_stopping_rejects_double(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.mark_stopping(tid)
        with self.assertRaises(IllegalTransition):
            reg.mark_stopping(tid)

    def test_retire_from_spawning_then_unknown(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.retire(tid)  # failed spawn: retire straight from SPAWNING
        with self.assertRaises(UnknownTile):
            reg.get(tid)
        with self.assertRaises(UnknownTile):
            reg.retire(tid)  # retiring twice is a mistake, not a no-op

    def test_unknown_id_raises_on_every_operation(self):
        reg = TileRegistry()
        ops = (
            lambda: reg.get("nope"),
            lambda: reg.attach_process("nope", FakeProc(1)),
            lambda: reg.attach_ipc("nope", object()),
            lambda: reg.set_hwnd("nope", 1),
            lambda: reg.mark_stopping("nope"),
            lambda: reg.retire("nope"),
        )
        for op in ops:
            with self.assertRaises(UnknownTile):
                op()

    def test_records_are_frozen_snapshots(self):
        reg = TileRegistry()
        tid = reg.register()
        before = reg.get(tid)
        reg.attach_process(tid, FakeProc(7))
        after = reg.get(tid)
        self.assertIs(before.state, TileState.SPAWNING)  # handed-out record never mutates
        self.assertIs(after.state, TileState.RUNNING)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            before.state = TileState.RUNNING


class TestHandles(unittest.TestCase):
    def test_attached_handles_visible_via_get(self):
        reg = TileRegistry()
        tid = reg.register()
        ipc = object()
        reg.attach_ipc(tid, ipc)
        reg.set_hwnd(tid, 0xABCD10000)  # above 32 bits on purpose: handles are 64-bit
        tile = reg.get(tid)
        self.assertIs(tile.ipc, ipc)
        self.assertEqual(tile.hwnd, 0xABCD10000)
        self.assertEqual(reg.hwnds(), {0xABCD10000})
        self.assertEqual(reg.find_by_hwnd(0xABCD10000), tid)

    def test_handle_attaches_allowed_while_stopping(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.attach_process(tid, FakeProc(1))
        reg.mark_stopping(tid)
        reg.attach_ipc(tid, object())
        reg.set_hwnd(tid, 99)  # a window discovered late must still be recordable
        tile = reg.get(tid)
        self.assertIs(tile.state, TileState.STOPPING)
        self.assertEqual(tile.hwnd, 99)
        self.assertIsNotNone(tile.ipc)

    def test_reverse_lookups(self):
        reg = TileRegistry()
        t1, t2 = reg.register(), reg.register()
        reg.attach_process(t1, FakeProc(101))
        reg.attach_process(t2, FakeProc(102))
        reg.set_hwnd(t1, 11)
        reg.set_hwnd(t2, 12)
        self.assertEqual(reg.find_by_pid(101), t1)
        self.assertEqual(reg.find_by_pid(102), t2)
        self.assertIsNone(reg.find_by_pid(103))
        self.assertEqual(reg.find_by_hwnd(11), t1)
        self.assertEqual(reg.find_by_hwnd(12), t2)
        self.assertIsNone(reg.find_by_hwnd(13))
        self.assertEqual(reg.pids(), {101, 102})

    def test_retired_hwnd_leaves_the_hwnd_set(self):
        reg = TileRegistry()
        tid = reg.register()
        reg.set_hwnd(tid, 55)
        reg.retire(tid)
        self.assertEqual(reg.hwnds(), set())
        self.assertIsNone(reg.find_by_hwnd(55))

    def test_hwnd_uniqueness_not_enforced(self):
        # Documented behaviour: HWND values are recycled aggressively, so a
        # stale hwnd on a not-yet-retired tile must not blow up a fresh set.
        reg = TileRegistry()
        t1, t2 = reg.register(), reg.register()
        reg.set_hwnd(t1, 77)
        reg.set_hwnd(t2, 77)
        self.assertEqual(reg.hwnds(), {77})
        self.assertIn(reg.find_by_hwnd(77), (t1, t2))


class TestPidUniqueness(unittest.TestCase):
    def test_duplicate_pid_raises(self):
        reg = TileRegistry()
        t1, t2 = reg.register(), reg.register()
        reg.attach_process(t1, FakeProc(999))
        with self.assertRaises(PidInUse):
            reg.attach_process(t2, FakeProc(999))
        self.assertIs(reg.get(t2).state, TileState.SPAWNING)  # rejected attach changes nothing

    def test_pid_reusable_after_retire(self):
        reg = TileRegistry()
        t1, t2 = reg.register(), reg.register()
        reg.attach_process(t1, FakeProc(999))
        reg.retire(t1)
        reg.attach_process(t2, FakeProc(999))  # Windows reused the pid of a retired tile
        self.assertEqual(reg.find_by_pid(999), t2)


class TestReads(unittest.TestCase):
    def test_len_contains_live_ids_agree(self):
        reg = TileRegistry()
        ids = [reg.register() for _ in range(3)]
        reg.retire(ids[0])
        self.assertEqual(len(reg), 2)
        self.assertEqual(set(reg.ids()), set(ids[1:]))
        self.assertNotIn(ids[0], reg)
        self.assertIn(ids[1], reg)
        self.assertEqual({t.id for t in reg.live()}, set(ids[1:]))


class TestConcurrency(unittest.TestCase):
    def test_lifecycle_hammer_with_reader(self):
        # Writers run full lifecycles; a reader loops over live()/hwnds()/pids()
        # the whole time. Unlocked iteration would raise 'dictionary changed
        # size during iteration' inside the reader, or writers would collide.
        reg = TileRegistry()
        errors = []
        stop = threading.Event()
        writers, per = 6, 150

        def reader():
            while not stop.is_set():
                try:
                    for tile in reg.live():
                        if tile.state not in TileState:
                            errors.append(ValueError(f"bad state: {tile!r}"))
                    reg.hwnds()
                    reg.pids()
                    reg.ids()
                    len(reg)
                except Exception as exc:  # anything at all is a failure here
                    errors.append(exc)
                    return

        def worker(index):
            base = 1000 * (index + 1)
            try:
                for i in range(per):
                    tid = reg.register()
                    reg.attach_process(tid, FakeProc(base + i))
                    reg.set_hwnd(tid, 0x20000 + base + i)
                    reg.mark_stopping(tid)
                    reg.retire(tid)
            except Exception as exc:
                errors.append(exc)

        reader_thread = threading.Thread(target=reader)
        reader_thread.start()
        worker_threads = [threading.Thread(target=worker, args=(i,)) for i in range(writers)]
        for t in worker_threads:
            t.start()
        for t in worker_threads:
            t.join()
        stop.set()
        reader_thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(reg), 0)

    def test_concurrent_generated_ids_are_unique(self):
        reg = TileRegistry()
        writers, per = 6, 120
        errors = []
        collected = [[] for _ in range(writers)]

        def worker(index):
            try:
                for _ in range(per):
                    collected[index].append(reg.register())
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(writers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        flat = [tid for ids in collected for tid in ids]
        self.assertEqual(len(flat), writers * per)
        self.assertEqual(len(set(flat)), len(flat))  # no two registrations share an id
        self.assertEqual(len(reg), len(flat))

    def test_contended_explicit_register_has_one_winner(self):
        # Check-and-insert must be one lock acquisition: six threads racing
        # for the same explicit id produce exactly one winner and TileExists
        # for the rest, never two live entries or a lost TileExists.
        reg = TileRegistry()
        writers = 6
        winners = []
        errors = []
        barrier = threading.Barrier(writers)

        def worker():
            barrier.wait()
            try:
                winners.append(reg.register("contended"))
            except TileExists:
                pass
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(writers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(winners), 1)
        self.assertIn("contended", reg)


if __name__ == "__main__":
    unittest.main()