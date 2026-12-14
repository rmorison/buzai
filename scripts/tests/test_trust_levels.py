"""`make trust-levels`: strict / balanced / relaxed per connector.

Issue #46. The level is computed from each tool's legs; the always-gate list must come
through every level untouched, so that is checked against the gate itself, not just
against the written file. Runs against a temp copy of the shipped config only.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_trust_promote import OK, shipped_config
from scripts.trust_levels import PRESETS, change_for, connectors, details, run, summary
from scripts.trust_promote import Configs, always_gate_problems, looks_like_a_change, write_change
from trust.gate import GateConfig, gate
from trust.model import Decision

CAL = "mcp__claude_ai_Google_Calendar__"


class LevelsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cdir = shipped_config(self.root)
        self.local = self.cdir / "policy.local.toml"

    def tearDown(self):
        self._tmp.cleanup()

    def cfg(self) -> Configs:
        return Configs.load(self.cdir)

    def decide(self, tool: str, tool_input=None) -> Decision:
        work = self.root / "gate"
        work.mkdir(exist_ok=True)
        prov = work / "provenance.json"
        prov.write_text(json.dumps({"kind": "owner", "turn_id": 1}))
        os.environ["BUZAI_PROVENANCE_FILE"] = str(prov)
        try:
            gc = GateConfig(
                config_dir=self.cdir,
                state_dir=str(work / "legstate"),
                audit_dir=str(work / "audit"),
            )
            # a fresh session per call, so trifecta legs never accumulate across checks
            event = {"session_id": tool, "tool_name": tool, "tool_input": tool_input or {}}
            return gate(event, gc).decision
        finally:
            os.environ.pop("BUZAI_PROVENANCE_FILE", None)

    def session(self, answers):
        it = iter(answers)
        lines: list[str] = []
        rc = run(
            config_dir=self.cdir,
            is_tty=True,
            ask=lambda prompt: (lines.append(prompt), next(it))[1],
            validate=OK,
            out=lines.append,
        )
        return rc, "\n".join(lines)


class TestConnectors(LevelsTest):
    def test_every_preset_connector_is_offered(self):
        names = [c.display for c in connectors(self.cfg())]
        for name in ("Gmail", "Google Calendar", "Google Drive", "Todoist", "Dropbox", "Xero"):
            self.assertIn(name, names)

    def test_tools_are_sorted_by_their_legs(self):
        cal = next(c for c in connectors(self.cfg()) if c.display == "Google Calendar")
        self.assertIn(f"{CAL}list_events", cal.reads)
        self.assertIn(f"{CAL}create_event", cal.changes)
        self.assertEqual(cal.always_asks, [f"{CAL}delete_event"])
        self.assertNotIn(f"{CAL}delete_event", cal.reads + cal.changes)

    def test_the_shipped_read_catalog_holds_only_reads(self):
        # read_tools is a list of names the gate ignores; nothing in it may look like a
        # change or carry a send leg, or a level would promote it as a read
        for conn in connectors(self.cfg()):
            with self.subTest(conn=conn.display):
                self.assertEqual(conn.skipped, [])
                for tool in conn.reads:
                    self.assertFalse(self.cfg().is_send(tool), tool)
                    self.assertFalse(looks_like_a_change(tool), tool)

    def test_a_gmail_send_is_in_no_level(self):
        every = [t for c in connectors(self.cfg()) for t in c.reads + c.changes]
        self.assertNotIn("mcp__claude_ai_Gmail__send_message", every)

    def test_gmail_sends_keep_their_recipient_gated_class(self):
        # A level remapping them to gmail_send would drop the send_email gate on a send
        # with no visible recipient (#55), so levels leave them alone and say where.
        gmail = next(c for c in connectors(self.cfg()) if c.display == "Gmail")
        self.assertEqual(
            sorted(gmail.own_class["send_email"]),
            sorted(f"mcp__claude_ai_Gmail__{t}" for t in ("send_message", "reply", "forward")),
        )
        self.assertTrue(any("CLASS=send_email" in line for line in summary(gmail)))


class TestLevelsNeverTouchTheAlwaysGate(LevelsTest):
    def test_at_every_level(self):
        ag_tools = [
            tool
            for tool, cls in self.cfg().policy["classes_of"].items()
            if cls in self.cfg().always_gate
        ]
        self.assertIn(f"{CAL}delete_event", ag_tools)
        for level in PRESETS:
            with self.subTest(level=level):
                conns = connectors(self.cfg())
                change = change_for({c.display: level for c in conns}, conns)
                for tool in change.classes_of:
                    self.assertNotIn(self.cfg().class_of(tool), self.cfg().always_gate, tool)
                self.assertFalse(set(change.classes) & self.cfg().always_gate)
                write_change(self.cdir, change, OK)
                self.assertEqual(always_gate_problems(self.cdir), [])
                for tool in ag_tools:
                    self.assertEqual(self.decide(tool), Decision.ASK, f"{level}: {tool}")

    def test_relaxed_still_asks_for_a_new_recipient(self):
        conns = connectors(self.cfg())
        write_change(self.cdir, change_for({"Google Drive": "relaxed"}, conns), OK)
        drive = "mcp__claude_ai_Google_Drive__create_file"
        self.assertEqual(self.decide(drive), Decision.ALLOW)  # notify runs
        self.assertEqual(self.decide(drive, {"to": "someone@example.com"}), Decision.ASK)


class TestWhatEachLevelDoes(LevelsTest):
    def write(self, level):
        conns = connectors(self.cfg())
        write_change(self.cdir, change_for({"Google Calendar": level}, conns), OK)

    def test_strict(self):
        self.write("strict")
        self.assertEqual(self.decide(f"{CAL}list_events"), Decision.ASK)
        self.assertEqual(self.decide(f"{CAL}create_event"), Decision.ASK)

    def test_balanced(self):
        self.write("balanced")
        self.assertEqual(self.decide(f"{CAL}list_events"), Decision.ALLOW)
        self.assertEqual(self.decide(f"{CAL}create_event"), Decision.ASK)

    def test_relaxed(self):
        self.write("relaxed")
        self.assertEqual(self.decide(f"{CAL}list_events"), Decision.ALLOW)
        self.assertEqual(self.cfg().level_of_tool(f"{CAL}create_event"), "notify")

    def test_back_to_strict(self):
        self.write("relaxed")
        self.write("strict")
        self.assertEqual(self.decide(f"{CAL}list_events"), Decision.ASK)


class TestTheLoop(LevelsTest):
    def n(self):
        return len(connectors(self.cfg()))

    def test_refuses_without_a_terminal(self):
        lines: list[str] = []
        rc = run(config_dir=self.cdir, is_tty=False, validate=OK, out=lines.append)
        self.assertEqual(rc, 1)
        self.assertIn("terminal", "\n".join(lines))
        self.assertFalse(self.local.exists())

    def test_enter_everywhere_changes_nothing(self):
        rc, out = self.session([""] * self.n())
        self.assertEqual(rc, 0)
        self.assertIn("Nothing to change", out)
        self.assertFalse(self.local.exists())

    def test_rerun_shows_the_level_and_is_idempotent(self):
        answers = ["", "b"] + [""] * (self.n() - 2) + ["y"]
        rc, out = self.session(answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("Google Calendar — balanced", out)
        text = self.local.read_text()
        self.assertIn('"Google Calendar" = "balanced"', text)

        rc, out = self.session(answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("Enter = keep balanced", out)
        self.assertIn("already set", out)
        self.assertEqual(self.local.read_text(), text)

    def test_declining_writes_nothing(self):
        rc, _ = self.session(["", "r"] + [""] * (self.n() - 2) + ["n"])
        self.assertEqual(rc, 1)
        self.assertFalse(self.local.exists())


class TestDetails(LevelsTest):
    """`?` prints what each level lets the connector do, tool by tool, then asks again."""

    def cal(self):
        return next(c for c in connectors(self.cfg()) if c.display == "Google Calendar")

    def test_it_lists_every_tool_under_each_level(self):
        text = "\n".join(details(self.cal()))
        for level in ("strict", "balanced", "relaxed", "at every level"):
            self.assertIn(level, text)
        for tool in ("list_events", "suggest_time", "create_event", "respond_to_event"):
            self.assertIn(tool, text)  # in full, not cut to "and 2 more"
        self.assertIn("run, then tell you: create_event", text.replace("\n        ", " "))
        self.assertIn("always ask (deletes, share links, money): delete_event", text)

    def test_strict_asks_for_everything(self):
        text = "\n".join(details(self.cal()))
        strict = text[text.index("    strict") : text.index("    balanced")]
        self.assertIn("ask first:", strict)
        self.assertNotIn("without asking", strict)

    def test_a_tool_in_its_own_class_is_named_with_that_class(self):
        gmail = next(c for c in connectors(self.cfg()) if c.display == "Gmail")
        self.assertIn("class 'send_email'", "\n".join(details(gmail)))

    def test_question_mark_prints_details_then_asks_again(self):
        answers = ["", "?", "?", "b"] + [""] * (len(connectors(self.cfg())) - 2) + ["y"]
        rc, out = self.session(answers)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("What each level means for Google Calendar"), 2)
        self.assertIn("Google Calendar — balanced", out)
        self.assertIn('"Google Calendar" = "balanced"', self.local.read_text())


if __name__ == "__main__":
    unittest.main()
