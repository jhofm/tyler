"""Functional-suite helpers: the case job owns and kills the driver's tree (§15).

spawn_in_case_job must hand back a *running* process - CREATE_SUSPENDED holds
the child at the loader until the job assignment, so a missed resume would hang
every mpv case - and releasing the job must terminate its members. That is the
whole cleanup contract the window suites rely on instead of reopening a bare
PID Windows may have recycled, including releasing a job whose child already
exited.
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
TESTS = os.path.dirname(HERE)                              # tests
ROOT = os.path.dirname(TESTS)                              # repo root
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

import functional.support as support


class TestCaseJob(unittest.TestCase):
    def test_spawned_child_runs_and_releasing_a_reaped_job_is_safe(self):
        """The suspended child is resumed and runs to completion; the job outlives
        its members, so releasing it after the child exited must not raise."""
        job = support.new_case_job()
        # Cleanup is registered *before* the spawn: a timeout or a failed
        # spawn must release the job too, not just strand it with its child.
        self.addCleanup(support.release_case_job, job)
        proc = support.spawn_in_case_job(job, [support.PYTHON, "-c", "print('alive')"])
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(out.strip(), "alive",
                         "the suspended child never ran: the resume failed")

    def test_releasing_the_job_terminates_its_member(self):
        """Terminating the job is the timeout cleanup: a member that would sleep
        for a minute is dead promptly, so a hung driver cannot strand players."""
        job = support.new_case_job()
        try:
            # The spawn is *inside* the guard: a spawn failure releases the
            # job as well, not just a failed assertion.
            proc = support.spawn_in_case_job(
                job, [support.PYTHON, "-c", "import time; time.sleep(60)"])
            self.assertIsNone(proc.poll(),
                              "the child died on startup instead of running")
        finally:
            support.release_case_job(job)
        code = proc.wait(timeout=10)
        # The child wrote nothing and is dead: close the pipes it left open,
        # or their wrappers end up as unclosed-file ResourceWarnings at GC.
        proc.stdout.close()
        proc.stderr.close()
        self.assertNotEqual(code, 0,
                            "the job did not terminate its member; the sleep ran out")


if __name__ == "__main__":
    unittest.main()