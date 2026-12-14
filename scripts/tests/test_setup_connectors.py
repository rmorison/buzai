"""Setup's connectors pause: Enter means "connected, carry on"; skipping is a typed choice.

Most owners want claude.ai connectors, so the default answer continues setup as if they
were connected, and going without them is spelled out (smoke-test finding: "Skip
freely" with a y/N prompt did not say what was skipped).
"""

import os
import pty
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_host_bootstrap import INSTALL_SH, say_function, shell_function

MARKER = ".buzai/setup-connectors-done"


class TestTheConnectorsPause(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        (self.work / ".buzai").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def run_step(self, typed: bytes | None) -> subprocess.CompletedProcess:
        script = (
            say_function()
            + 'pause_exit() { printf "PAUSED: %s\\n" "$*"; exit 3; }\n'
            + 'checkout_display() { echo "~/buzai-assistant"; }\n'
            + shell_function("connectors_pause")
            + "connectors_pause\necho CONTINUED\n"
        )
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.work)}
        kw = dict(cwd=self.work, env=env, capture_output=True, text=True, timeout=30)
        if typed is None:
            return subprocess.run(["bash", "-c", script], stdin=subprocess.DEVNULL, **kw)
        leader, follower = pty.openpty()
        try:
            os.write(leader, typed)
            return subprocess.run(["bash", "-c", script], stdin=follower, **kw)
        finally:
            os.close(leader)
            os.close(follower)

    def recorded(self) -> bool:
        return (self.work / MARKER).exists()

    def test_it_says_what_going_without_costs(self):
        res = self.run_step(b"\n")
        self.assertIn("claude.ai/settings/connectors", res.stdout)
        self.assertIn("Without connectors", res.stdout)
        self.assertIn("type  skip", res.stderr)  # read -p prompts on stderr

    def test_enter_means_connected_and_continues(self):
        res = self.run_step(b"\n")
        self.assertIn("CONTINUED", res.stdout)
        self.assertIn("/mcp", res.stdout)
        self.assertTrue(self.recorded())

    def test_skip_continues_and_says_how_to_come_back(self):
        res = self.run_step(b"skip\n")
        self.assertIn("CONTINUED", res.stdout)
        self.assertIn("skipped", res.stdout)
        self.assertIn("make trust-levels", res.stdout)
        self.assertTrue(self.recorded())

    def test_anything_else_stops_without_recording(self):
        res = self.run_step(b"later\n")
        self.assertEqual(res.returncode, 3)
        self.assertNotIn("CONTINUED", res.stdout)
        self.assertFalse(self.recorded())

    def test_no_terminal_stops_with_the_marker_to_touch(self):
        res = self.run_step(None)
        self.assertEqual(res.returncode, 3)
        self.assertIn(f"touch ~/buzai-assistant/{MARKER}", res.stdout)
        self.assertFalse(self.recorded())

    def test_a_recorded_step_is_not_asked_again(self):
        (self.work / MARKER).touch()
        res = self.run_step(None)
        self.assertIn("CONTINUED", res.stdout)
        self.assertIn("done earlier", res.stdout)

    def test_the_step_no_longer_calls_it_skippable_or_y_n(self):
        text = INSTALL_SH.read_text()
        step = text[text.index('step "3/10') : text.index('step "4/10')]
        self.assertNotIn("Skip freely", step)
        self.assertNotIn("optional", step)
        self.assertIn("connectors_pause", step)
