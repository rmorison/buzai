"""#61: recipient checks reach nested fields; a send whose recipients are in free text or
absent always asks."""

import unittest

from trust.always_gate import _extract_recipients
from trust.model import Decision
from trust.tests.test_gate import GateTestBase

CAL = "mcp__claude_ai_Google_Calendar__"
DBX = "mcp__claude_ai_DropboxMCP__"
KNOWN = 'recipients = ["friend@example.com"]\n'


class TestPaths(unittest.TestCase):
    def test_keys_lists_and_nested_paths(self):
        inp = {
            "to": ["a@x"],
            "cc": "b@x",
            "attendees": [{"email": "c@x"}, {"displayName": "no email"}, "junk"],
            "recipients": [{"email_address": "d@x", "role": "reader"}],
        }
        got = _extract_recipients(
            inp, ["to", "cc", "attendees[].email", "recipients[].email_address", "recipients"]
        )
        self.assertEqual(got, ["a@x", "b@x", "c@x", "d@x"])

    def test_missing_or_wrong_shapes_yield_nothing(self):
        for inp in ({}, {"attendees": "c@x"}, {"attendees": {"email": "c@x"}}, {"to": {"x": 1}}):
            self.assertEqual(_extract_recipients(inp, ["attendees[].email", "to"]), [], inp)


class TestGate(GateTestBase):
    def promoted(self, classes_of, local_legs=""):
        policy = (
            "[classes_of]\n"
            + "".join(f'"{t}" = "{c}"\n' for t, c in classes_of.items())
            + "\n[classes]\n"
            + "".join(f'{c} = "auto"\n' for c in set(classes_of.values()))
        )
        cdir = self.fixture_config(known=KNOWN)
        (cdir / "policy.local.toml").write_text(policy)
        if local_legs:
            with (cdir / "connector-legs.local.toml").open("a") as fh:
                fh.write("\n" + local_legs)
        self.set_provenance({"kind": "owner", "turn_id": 1})
        return self.cfg(cdir)

    def test_a_new_calendar_attendee_asks_even_when_promoted(self):
        cfg = self.promoted({f"{CAL}create_event": "cal_send"})
        res = self.run_call(
            cfg, "a1", f"{CAL}create_event", {"attendees": [{"email": "stranger@example.com"}]}
        )
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("stranger@example.com", res.reason)

    def test_a_known_attendee_or_none_follows_promotion(self):
        cfg = self.promoted({f"{CAL}create_event": "cal_send"})
        for i, inp in enumerate(({"attendees": [{"email": "friend@example.com"}]}, {})):
            res = self.run_call(cfg, f"a2{i}", f"{CAL}create_event", {"summary": "x", **inp})
            self.assertEqual(res.decision, Decision.ALLOW, inp)

    def test_free_text_and_absent_recipients_always_ask(self):
        cfg = self.promoted(
            {
                f"{DBX}paper_comment": "dbx_send",
                f"{DBX}sign_send_signature_request_reminders": "dbx_send",
                f"{DBX}sign_cancel_signature_request": "dbx_send",
                "mcp__claude_ai_Google_Drive__request_access": "drive_send",
            }
        )
        for i, (tool, where) in enumerate(
            (
                (f"{DBX}paper_comment", "in free text"),
                (f"{DBX}sign_send_signature_request_reminders", "not in the request"),
                (f"{DBX}sign_cancel_signature_request", "not in the request"),
                ("mcp__claude_ai_Google_Drive__request_access", "not in the request"),
            )
        ):
            res = self.run_call(cfg, f"u{i}", tool, {"text": "@friend@example.com hi"})
            self.assertEqual(res.decision, Decision.ASK, tool)
            self.assertIn(where, res.reason, tool)

    def test_a_file_request_is_a_share_link(self):
        cfg = self.promoted({})
        res = self.run_call(cfg, "fr", f"{DBX}create_file_request", {"path": "/in"})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("share_link", res.reason)

    def test_a_fields_send_naming_nobody_asks(self):
        cfg = self.promoted({f"{DBX}sign_create_signature_request_draft": "dbx_send"})
        tool = f"{DBX}sign_create_signature_request_draft"
        res = self.run_call(cfg, "f1", tool, {"title": "x"})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("no visible recipient", res.reason)
        res = self.run_call(cfg, "f2", tool, {"signers": [{"emailAddress": "s@example.com"}]})
        self.assertIn("s@example.com", res.reason)
        res = self.run_call(cfg, "f3", tool, {"signers": [{"emailAddress": "friend@example.com"}]})
        self.assertEqual(res.decision, Decision.ALLOW)

    def test_a_local_server_gets_nested_recipients_and_markers(self):
        legs = (
            '[[rule]]\nmatch = "mcp__mysheets__share_spreadsheet"\nlegs = ["external_send"]\n'
            'recipients = "fields"\n\n'
            '[[rule]]\nmatch = "mcp__mymail__email_command"\nlegs = ["external_send"]\n'
            'recipients = "free_text"\n'
        )
        cfg = self.promoted(
            {"mcp__mysheets__share_spreadsheet": "s_send", "mcp__mymail__email_command": "m_send"},
            legs,
        )
        res = self.run_call(
            cfg,
            "l1",
            "mcp__mysheets__share_spreadsheet",
            {"recipients": [{"email_address": "stranger@example.com", "role": "writer"}]},
        )
        self.assertIn("stranger@example.com", res.reason or "")
        res = self.run_call(cfg, "l2", "mcp__mymail__email_command", {"command": "RCPT TO:<x@y>"})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("free text", res.reason)

    def test_a_local_marker_can_only_tighten(self):
        legs = f'[[rule]]\nmatch = "{CAL}create_event"\nlegs = []\nrecipients = "none"\n'
        cfg = self.promoted({f"{CAL}create_event": "cal_send"}, legs)
        res = self.run_call(cfg, "t1", f"{CAL}create_event", {"summary": "x"})
        self.assertEqual(res.decision, Decision.ASK)


if __name__ == "__main__":
    unittest.main()
