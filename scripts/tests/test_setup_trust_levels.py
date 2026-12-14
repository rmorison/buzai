"""Setup's optional trust-level step (issue #46) never blocks and is easy to skip.

The step runs `offer_trust_levels`, lifted out of install.sh and run on its own with a
stub `make` that records its calls, the way test_host_bootstrap.py runs the other setup
helpers. A pseudo-terminal stands in for the owner at a TTY.
"""

import os
import pty
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_host_bootstrap import INSTALL_SH, say_function, shell_function

MARKER = ".buzai/setup-trust-levels-done"


class TestTheTrustLevelStep(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        (self.work / ".buzai").mkdir()
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.calls = self.work / "make-calls"
        stub = self.bin / "make"
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{self.calls}"\n')
        stub.chmod(0o755)

    def tearDown(self):
        self._tmp.cleanup()

    def run_step(self, typed: bytes | None) -> subprocess.CompletedProcess:
        script = say_function() + shell_function("offer_trust_levels") + "offer_trust_levels\n"
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.work)}
        if typed is None:
            return subprocess.run(
                ["bash", "-c", script],
                cwd=self.work,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
        leader, follower = pty.openpty()
        try:
            os.write(leader, typed)
            return subprocess.run(
                ["bash", "-c", script],
                cwd=self.work,
                env=env,
                stdin=follower,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(leader)
            os.close(follower)

    def made(self) -> str:
        return self.calls.read_text() if self.calls.exists() else ""

    def test_no_terminal_skips_without_asking_or_recording(self):
        run = self.run_step(None)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("skipped (no terminal)", run.stdout)
        self.assertIn("make trust-levels", run.stdout)
        self.assertEqual(self.made(), "")
        self.assertFalse((self.work / MARKER).exists())

    def test_enter_at_a_terminal_skips_and_records(self):
        run = self.run_step(b"\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("skipped", run.stdout)
        self.assertEqual(self.made(), "")
        self.assertTrue((self.work / MARKER).exists())

    def test_yes_runs_trust_levels(self):
        run = self.run_step(b"y\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.made().strip(), "trust-levels")
        self.assertTrue((self.work / MARKER).exists())

    def test_a_failed_trust_levels_does_not_stop_setup(self):
        (self.bin / "make").write_text("#!/bin/sh\nexit 2\n")
        run = self.run_step(b"y\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("everything stays strict", run.stdout)

    def test_a_recorded_answer_is_not_asked_again(self):
        (self.work / MARKER).touch()
        run = self.run_step(None)
        self.assertIn("chosen earlier", run.stdout)
        self.assertEqual(self.made(), "")


class TestTheStepIsWiredIn(unittest.TestCase):
    def setUp(self):
        self.text = INSTALL_SH.read_text()

    def test_it_follows_the_connectors_pause_and_the_venv(self):
        steps = re.findall(r'^  step "(\d+)/(\d+) ([^"]*)"', self.text, re.M)
        titles = [t for _, _, t in steps]
        at = next(i for i, t in enumerate(titles) if t.startswith("Trust level"))
        self.assertTrue(titles[at - 2].startswith("Managed connectors"))
        self.assertTrue(titles[at - 1].startswith("Pinned Python venv"))  # it needs Python
        body = self.text[self.text.index(f'step "{steps[at][0]}/') :]
        self.assertIn("offer_trust_levels", body.split("step ", 2)[1])

    def test_step_numbers_count_up_to_the_total(self):
        steps = re.findall(r'^  step "(\d+)/(\d+) ', self.text, re.M)
        total = {int(n) for _, n in steps}
        self.assertEqual(len(total), 1, steps)
        self.assertEqual([int(i) for i, _ in steps], list(range(1, total.pop() + 1)))

    def test_step_references_in_messages_match(self):
        # the not-live message sends the owner back to the consent step by number
        consent = re.search(r'step "(\d+)/\d+ Remote Control consent', self.text).group(1)
        self.assertIn(f"prime (step {consent})", self.text)


if __name__ == "__main__":
    unittest.main()
