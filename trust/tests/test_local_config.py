"""#60: an owner's *.local.toml adds to the shipped trust config; it never replaces a
shipped list or loosens a shipped classification."""

import tempfile
import unittest
from pathlib import Path

from trust import classify
from trust.config_loader import load_config
from trust.model import Decision, Leg
from trust.tests.test_gate import GateTestBase, copy_shipped

GMAIL = "mcp__claude_ai_Gmail__"
CAL = "mcp__claude_ai_Google_Calendar__"


class LocalConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = copy_shipped(Path(self._tmp.name) / "config")
        (self.cdir / "connector-legs.local.toml").unlink()  # start from shipped only

    def tearDown(self):
        self._tmp.cleanup()

    def local(self, name, text):
        (self.cdir / f"{name}.local.toml").write_text(text)

    def legs(self, tool):
        return classify.classify(tool, {}, load_config("connector-legs", self.cdir))


class TestLocalRulesAdd(LocalConfigTest):
    def test_a_local_server_is_classified_and_shipped_rules_still_apply(self):
        self.local(
            "connector-legs",
            '[[rule]]\nmatch = "mcp__email__*"\nlegs = ["private_read"]\n'
            "ingests_untrusted = true\n\n"
            '[[rule]]\nmatch = "mcp__email__send_email"\nlegs = ["external_send"]\n',
        )
        self.assertEqual(
            self.legs("mcp__email__get_emails_content"),
            {Leg.PRIVATE_READ, Leg.UNTRUSTED_CONTENT},
        )
        self.assertIn(Leg.EXTERNAL_SEND, self.legs("mcp__email__send_email"))
        self.assertIn(Leg.EXTERNAL_SEND, self.legs(f"{GMAIL}send_message"))
        self.assertEqual(self.legs(f"{CAL}list_events"), {Leg.PRIVATE_READ, Leg.UNTRUSTED_CONTENT})

    def test_a_local_rule_cannot_take_a_leg_from_a_shipped_send(self):
        self.local("connector-legs", f'[[rule]]\nmatch = "{GMAIL}send_message"\nlegs = []\n')
        self.assertIn(Leg.EXTERNAL_SEND, self.legs(f"{GMAIL}send_message"))

    def test_a_local_wildcard_cannot_strip_a_shipped_connector(self):
        self.local("connector-legs", f'[[rule]]\nmatch = "{GMAIL}*"\nlegs = []\n')
        self.assertEqual(
            self.legs(f"{GMAIL}search_threads"), {Leg.PRIVATE_READ, Leg.UNTRUSTED_CONTENT}
        )
        self.assertIn(Leg.EXTERNAL_SEND, self.legs(f"{GMAIL}forward"))

    def test_a_local_rule_can_add_a_leg_to_a_shipped_tool(self):
        self.local(
            "connector-legs", f'[[rule]]\nmatch = "{CAL}list_events"\nlegs = ["external_send"]\n'
        )
        self.assertIn(Leg.EXTERNAL_SEND, self.legs(f"{CAL}list_events"))
        self.assertIn(Leg.PRIVATE_READ, self.legs(f"{CAL}list_events"))

    def test_a_malformed_local_rule_list_leaves_the_shipped_rules(self):
        self.local("connector-legs", 'rule = "oops"\n')
        self.assertIn(Leg.EXTERNAL_SEND, self.legs(f"{GMAIL}send_message"))

    def test_the_shipped_file_alone(self):
        self.local("connector-legs", '[[rule]]\nmatch = "mcp__email__*"\nlegs = []\n')
        shipped = load_config("connector-legs", self.cdir, include_local=False)
        self.assertFalse(any(r["match"] == "mcp__email__*" for r in shipped["rule"]))


class TestGateListsOnlyGrow(LocalConfigTest):
    def test_always_gate_classes_union(self):
        self.local("always-gate", 'classes = ["my_irreversible"]\n')
        classes = load_config("always-gate", self.cdir)["classes"]
        for cls in ("delete", "share_link", "Agent", "Task", "my_irreversible"):
            self.assertIn(cls, classes)

    def test_recipient_lists_union(self):
        self.local(
            "always-gate",
            'recipient_gated_classes = ["chat_post"]\nrecipient_fields = ["recipients"]\n',
        )
        ag = load_config("always-gate", self.cdir)
        self.assertIn("send_email", ag["recipient_gated_classes"])
        self.assertIn("chat_post", ag["recipient_gated_classes"])
        self.assertIn("to", ag["recipient_fields"])

    def test_known_recipients_stay_the_owners_to_replace(self):
        self.local("known-recipients", 'recipients = ["a@example.com"]\n')
        self.assertEqual(
            load_config("known-recipients", self.cdir)["recipients"], ["a@example.com"]
        )


class TestShippedGateBindingsHold(GateTestBase):
    def test_a_local_remap_cannot_move_a_delete_out_of_the_always_gate(self):
        cdir = self.fixture_config()
        (cdir / "policy.local.toml").write_text(
            f'[classes_of]\n"{CAL}delete_event" = "cal_ok"\n\n[classes]\ncal_ok = "auto"\n'
        )
        self.set_provenance({"kind": "owner", "turn_id": 1})
        res = self.run_call(self.cfg(cdir), "rb1", f"{CAL}delete_event", {"eventId": "x"})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("always-gate", res.reason)

    def test_a_local_remap_cannot_move_a_mail_send_out_of_send_email(self):
        cdir = self.fixture_config()
        (cdir / "policy.local.toml").write_text(
            f'[classes_of]\n"{GMAIL}send_message" = "mail_ok"\n\n[classes]\nmail_ok = "auto"\n'
        )
        self.set_provenance({"kind": "owner", "turn_id": 1})
        res = self.run_call(self.cfg(cdir), "rb2", f"{GMAIL}send_message", {"draftId": "d"})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("no visible recipient", res.reason)

    def test_a_local_promotion_of_an_ordinary_class_still_works(self):
        cdir = self.fixture_config()
        (cdir / "policy.local.toml").write_text(
            f'[classes_of]\n"{CAL}list_events" = "cal_read"\n\n[classes]\ncal_read = "auto"\n'
        )
        self.set_provenance({"kind": "owner", "turn_id": 1})
        res = self.run_call(self.cfg(cdir), "rb3", f"{CAL}list_events")
        self.assertEqual(res.decision, Decision.ALLOW)


if __name__ == "__main__":
    unittest.main()
