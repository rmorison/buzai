"""`/trust-review` proposes; it never applies (issue #46).

The summarizer reads the audit log and prints `make trust-promote` commands for the owner
to run. It must never propose an always-gate class or Bash, must not claim approvals the
log cannot show, and the project command that drives it must never tell the assistant to
run a promotion itself.
"""

import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.tests.test_trust_promote import OK, shipped_config
from scripts.trust_promote import Configs, run
from scripts.trust_review import asked_by_policy, main, propose, render

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMAND = REPO_ROOT / ".claude" / "commands" / "trust-review.md"
CAL = "mcp__claude_ai_Google_Calendar__"


def entry(tool, decision="ask", reason=None, ts="2026-12-08T10:00:00+00:00", cls=None):
    reason = reason or f"policy:review for '{cls or tool}' — approval required"
    e = {"ts": ts, "tool": tool, "decision": decision, "reason": reason, "action_class": cls}
    return json.dumps({"prev": "x", "entry": e, "hash": "h"})


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cdir = shipped_config(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def cfg(self) -> Configs:
        return Configs.load(self.cdir)

    def review(self, lines, min_count=3):
        return propose(asked_by_policy(lines), self.cfg(), min_count)


class TestCounting(ReviewTest):
    def test_counts_only_policy_asks(self):
        lines = [
            entry(f"{CAL}list_events", ts="2026-12-09T00:00:00+00:00"),
            entry(f"{CAL}list_events", ts="2026-12-08T00:00:00+00:00"),
            entry(f"{CAL}list_events", decision="allow", reason="policy:auto for 'x'"),
            entry(f"{CAL}list_events", reason="this turn now holds all three trifecta legs"),
            "not json",
            "",
        ]
        asked = asked_by_policy(lines)
        self.assertEqual(asked[f"{CAL}list_events"].count, 2)
        self.assertEqual(asked[f"{CAL}list_events"].first, "2026-12-08T00:00:00+00:00")


class TestProposals(ReviewTest):
    def test_reads_are_grouped_per_connector_with_a_runnable_command(self):
        lines = [entry(f"{CAL}list_events")] * 5 + [entry(f"{CAL}get_event")] * 3
        proposals, _ = self.review(lines)
        self.assertEqual(len(proposals), 1)
        cmd = proposals[0].command()
        self.assertEqual(
            cmd,
            "make trust-promote CLASS=google_calendar_read LEVEL=auto "
            f"TOOLS={CAL}list_events,{CAL}get_event",
        )
        self.assertEqual(proposals[0].count, 8)
        # the owner running it gets exactly that change
        rc = run(
            "promote",
            "google_calendar_read",
            "auto",
            [f"{CAL}list_events", f"{CAL}get_event"],
            yes=True,
            config_dir=self.cdir,
            validate=OK,
            out=lambda _: None,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.review(lines)[0], [], "promoted tools are not proposed again")

    def test_sends_are_proposed_at_notify(self):
        proposals, _ = self.review([entry(f"{CAL}create_event")] * 3)
        self.assertEqual(proposals[0].level, "notify")
        self.assertIn("CLASS=google_calendar_send", proposals[0].command())

    def test_below_the_threshold_is_not_proposed(self):
        self.assertEqual(self.review([entry(f"{CAL}list_events")] * 2)[0], [])

    def test_never_an_always_gate_class(self):
        # Even a forged or unexpected log that says the policy asked for a hard-gated tool
        # must not produce a command for it.
        lines = (
            [entry(f"{CAL}delete_event", cls="delete")] * 10
            + [entry("Agent")] * 10
            + [entry("mcp__claude_ai_Dropbox__create_shared_link", cls="share_link")] * 10
        )
        proposals, _ = self.review(lines)
        self.assertEqual(proposals, [])

    def test_never_an_always_gate_class_from_a_local_override(self):
        (self.cdir / "always-gate.local.toml").write_text(
            'classes = ["google_calendar_read", "delete", "Agent", "Task"]\n'
        )
        lines = [entry(f"{CAL}list_events")] * 5
        proposals, notes = self.review(lines)
        self.assertEqual(proposals, [])
        self.assertTrue(any("always-gate" in n for n in notes), notes)

    def test_never_bash(self):
        proposals, notes = self.review([entry("Bash")] * 50)
        self.assertEqual(proposals, [])
        self.assertTrue(any(n.startswith("Bash") for n in notes))

    def test_unclassified_and_misclassified_tools_are_explained_not_proposed(self):
        lines = [entry("mcp__nobody__thing")] * 4 + [
            entry("mcp__claude_ai_Gmail__send_message")
        ] * 4
        proposals, notes = self.review(lines)
        self.assertEqual(proposals, [])
        self.assertTrue(any("Unclassified" in n for n in notes))
        self.assertTrue(any("named like a change" in n for n in notes))


class TestOutput(ReviewTest):
    def test_says_asked_not_approved_and_prints_the_cd(self):
        proposals, notes = self.review([entry(f"{CAL}list_events")] * 4)
        text = render(proposals, notes, 3)
        self.assertIn("asked 4 times since 2026-12-08", text)
        self.assertIn("not approvals", text)
        self.assertNotRegex(text, r"(?i)you approved")
        self.assertIn("run this yourself, in your own terminal", text)
        self.assertRegex(text, r"\n +cd \S+\n +make trust-promote ")

    def test_main_is_read_only(self):
        log = self.root / "audit.jsonl"
        log.write_text("\n".join([entry(f"{CAL}list_events")] * 4) + "\n")
        before = {p.name: p.read_bytes() for p in self.cdir.iterdir()}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--log", str(log), "--config-dir", str(self.cdir)])
        self.assertEqual(rc, 0)
        self.assertIn("make trust-promote", buf.getvalue())
        self.assertEqual({p.name: p.read_bytes() for p in self.cdir.iterdir()}, before)

    def test_no_log_yet(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--log", str(self.root / "missing.jsonl"), "--config-dir", str(self.cdir)])
        self.assertEqual(rc, 0)
        self.assertIn("nothing to suggest", buf.getvalue())


class TestTheProjectCommand(unittest.TestCase):
    def setUp(self):
        self.text = COMMAND.read_text()

    def test_it_exists_and_is_not_gitignored(self):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", ".claude/commands/trust-review.md"],
            cwd=REPO_ROOT,
        )
        self.assertEqual(ignored.returncode, 1, "the command must be tracked, not ignored")

    def test_it_runs_the_read_only_summarizer(self):
        self.assertIn("scripts/trust_review.py", self.text)

    def test_it_never_tells_the_assistant_to_run_a_writer(self):
        writers = re.compile(r"trust-promote|trust-demote|trust-levels|trust_promote|trust_levels")
        for line in self.text.splitlines():
            if writers.search(line):
                self.assertRegex(
                    line,
                    r"(?i)never|print|owner|yourself|them",
                    f"a line naming a writer must forbid or hand it to the owner: {line!r}",
                )
        self.assertIn("Never run `make trust-promote`", self.text)
        # no pre-executed shell (`!`-prefixed backticks) anywhere in the command
        self.assertNotRegex(self.text, r"!`")

    def test_it_says_counts_are_asks_not_approvals(self):
        self.assertIn("not times the owner\n   approved", self.text)

    def test_it_forbids_editing_trust_config(self):
        self.assertIn("Never create or edit any file under `trust/config/`", self.text)


if __name__ == "__main__":
    unittest.main()
