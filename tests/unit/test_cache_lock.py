"""Unit tests for the cross-process cache-directory lock (docs/tyler-spec.md §9a).

The lock serialises scans that share a cache directory. The cross-process case
needs a child interpreter, so it lives here rather than in `test_cache_format.py`,
whose docstring promises to start no processes. The error-handling cases patch
`msvcrt.locking` for the duration of one call: a conflicting lock (EACCES or
EDEADLOCK - what msvcrt.locking reports on Windows) is the only error worth
waiting for, and the descriptor must be closed even when the explicit unlock
fails.
"""
import errno
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.cache import LOCK_NAME, LOCK_WAIT_NOTICE_SECONDS, cache_dir_lock

PYTHON = sys.executable


class TestCacheDirLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def test_the_lock_file_lives_in_the_cache_dir(self):
        with cache_dir_lock(self.dir):
            self.assertTrue(os.path.isfile(os.path.join(self.dir, LOCK_NAME)))

    def test_the_lock_is_released_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            with cache_dir_lock(self.dir):
                raise RuntimeError("boom")
        # A second acquire in the same process must succeed: the finally block
        # released the byte lock even though the body raised.
        with cache_dir_lock(self.dir):
            pass

    def test_a_second_handle_in_the_same_process_is_blocked(self):
        # msvcrt.locking conflicts per handle even inside one process, and is
        # not re-entrant: a scan acquires the lock exactly once, never nested.
        import msvcrt
        with cache_dir_lock(self.dir):
            fd = os.open(os.path.join(self.dir, LOCK_NAME),
                         os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with self.assertRaises(OSError):
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            finally:
                os.close(fd)

    def test_a_conflicting_lock_is_retried_until_it_can_be_taken(self):
        # The contention errnos are the only ones worth waiting for (§9a):
        # EACCES (what msvcrt.locking reports on Windows) then EDEADLOCK,
        # two conflicts then a success - the wait loop must retry, not
        # surface, not give up.
        import msvcrt
        real_locking = msvcrt.locking
        attempts = []

        def fake_locking(fd, mode, nbytes):
            attempts.append(mode)
            if mode == msvcrt.LK_NBLCK and len(attempts) <= 2:
                raise OSError([errno.EACCES, errno.EDEADLOCK][len(attempts) - 1],
                              "lock violation")
            return real_locking(fd, mode, nbytes)

        msvcrt.locking = fake_locking
        try:
            with cache_dir_lock(self.dir):
                pass
        finally:
            msvcrt.locking = real_locking
        self.assertEqual(attempts.count(msvcrt.LK_NBLCK), 3,
                         "a conflicting lock was not retried until taken")

    def test_a_lock_error_that_is_not_contention_surfaces_immediately(self):
        # A filesystem that rejects byte-range locks must not look like a
        # scan that never ends (§9a): an error outside the contention set
        # surfaces at once, with the lock path, instead of waiting out the
        # contention notice forever.
        import msvcrt
        real_locking = msvcrt.locking

        def fake_locking(fd, mode, nbytes):
            raise OSError(errno.EINVAL, "locking unsupported")

        msvcrt.locking = fake_locking
        started = time.monotonic()
        try:
            with self.assertRaises(OSError) as ctx:
                with cache_dir_lock(self.dir):
                    self.fail("the body ran although the lock was never taken")
        finally:
            msvcrt.locking = real_locking
        self.assertIn(LOCK_NAME, str(ctx.exception),
                      "the surfaced error does not name the lock")
        self.assertLess(time.monotonic() - started, LOCK_WAIT_NOTICE_SECONDS,
                        "a non-contention error was waited out like contention")

    def test_the_descriptor_is_closed_even_if_the_unlock_fails(self):
        import msvcrt
        real_locking = msvcrt.locking
        fds = []
        real_open = os.open

        def spy_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            fds.append(fd)
            return fd

        def fake_locking(fd, mode, nbytes):
            if mode == msvcrt.LK_UNLCK:
                raise OSError(errno.EACCES, "unlock failed")
            return real_locking(fd, mode, nbytes)

        msvcrt.locking = fake_locking
        os.open = spy_open
        try:
            with cache_dir_lock(self.dir):
                pass
        finally:
            msvcrt.locking = real_locking
            os.open = real_open
        self.assertEqual(len(fds), 1)
        with self.assertRaises(OSError):
            os.fstat(fds[0])  # EBADF: the failed unlock did not leak the descriptor.

    def test_a_second_process_waits_until_the_lock_is_released(self):
        child = (
            "import sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from src.cache import cache_dir_lock\n"
            "with cache_dir_lock(sys.argv[2]):\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(3)\n"
        )
        # Hold the lock *before* spawning: a child that took the lock first
        # would invert the wait assertions, and a slow interpreter startup
        # would let a bare poll() pass without the child ever reaching the
        # lock. The child's lock-wait notice (§9a) is the proof it is
        # blocked on this holder, so it is awaited before the holder lets go.
        with cache_dir_lock(self.dir):
            proc = subprocess.Popen([PYTHON, "-c", child, ROOT, self.dir],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True)
            lines = []

            def drain():
                for line in proc.stdout:
                    lines.append(line)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            deadline = time.monotonic() + LOCK_WAIT_NOTICE_SECONDS + 30
            notice = None
            while time.monotonic() < deadline:
                notice = next((ln for ln in lines if "waiting for the" in ln), None)
                if notice is not None or proc.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertIsNotNone(
                notice, f"the child never reached the lock wait: {''.join(lines)!r}")
            self.assertIsNone(
                proc.poll(),
                "the child exited while another process held the cache-dir lock")
        # The holder lets go: the child takes the lock, prints 'locked', exits.
        reader.join(timeout=60)
        proc.wait(timeout=60)
        # The drain thread is done with the pipe; close it so the wrapper does
        # not end up as an unclosed-file ResourceWarning at GC.
        proc.stdout.close()
        out = "".join(lines)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("locked", out)


if __name__ == "__main__":
    unittest.main()