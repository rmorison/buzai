"""#58: managed Slack, Google Docs/Sheets/Slides and Claude Docs are classified."""

from trust.model import Decision, Leg
from trust import classify
from trust.config_loader import load_config
from trust.tests.test_gate import GateTestBase

SLACK = "mcp__claude_ai_Slack__"


class TestPresets(GateTestBase):
    def legs(self, tool):
        if not hasattr(self, "_legs"):
            self._legs = load_config("connector-legs", self.fixture_config())
        return classify.classify(tool, {}, self._legs)

    def test_reads_are_private_and_untrusted(self):
        for tool in (
            f"{SLACK}slack_read_channel",
            "mcp__claude_ai_Google_Docs__read_doc",
            "mcp__claude_ai_Google_Sheets__get_values",
            "mcp__claude_ai_Google_Slides__read_presentation",
            "mcp__claude_ai_Claude_Docs__read",
        ):
            self.assertEqual(self.legs(tool), {Leg.PRIVATE_READ, Leg.UNTRUSTED_CONTENT}, tool)

    def test_writes_carry_the_send_leg(self):
        for tool in (
            f"{SLACK}slack_send_message",
            f"{SLACK}slack_add_reaction",
            "mcp__claude_ai_Google_Docs__update_doc",
            "mcp__claude_ai_Google_Sheets__update_values",
            "mcp__claude_ai_Google_Slides__update_presentation",
            "mcp__claude_ai_Claude_Docs__update",
        ):
            self.assertIn(Leg.EXTERNAL_SEND, self.legs(tool), tool)

    def promoted_cfg(self):
        cdir = self.fixture_config(known='recipients = ["D0MYDM"]\n')
        (cdir / "policy.local.toml").write_text('[classes]\nsend_message = "auto"\n')
        self.set_provenance({"kind": "owner", "turn_id": 1})
        return self.cfg(cdir)

    def test_a_slack_post_to_an_unknown_channel_asks_even_when_promoted(self):
        res = self.run_call(
            self.promoted_cfg(),
            "s1",
            f"{SLACK}slack_send_message",
            {"channel_id": "C0GENERAL", "message": "hi"},
        )
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("C0GENERAL", res.reason)

    def test_a_slack_post_to_a_known_dm_follows_promotion(self):
        res = self.run_call(
            self.promoted_cfg(),
            "s2",
            f"{SLACK}slack_send_message",
            {"channel_id": "D0MYDM", "message": "hi"},
        )
        self.assertEqual(res.decision, Decision.ALLOW)

    def test_a_new_dm_with_strangers_asks(self):
        res = self.run_call(
            self.promoted_cfg(), "s3", f"{SLACK}slack_create_conversation", {"user_ids": ["U9"]}
        )
        self.assertEqual(res.decision, Decision.ASK)

    def test_claude_docs_delete_is_hard_gated(self):
        self.set_provenance({"kind": "owner", "turn_id": 1})
        res = self.run_call(self.cfg(), "d1", "mcp__claude_ai_Claude_Docs__delete", {})
        self.assertEqual(res.decision, Decision.ASK)
        self.assertIn("always-gate", res.reason)
