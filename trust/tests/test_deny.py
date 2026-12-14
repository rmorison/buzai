"""#62: deny rules refuse a call outright, optionally only for some argument values, at
every tier and ahead of every other check. Local denies add; shipped ones stay."""

from trust.config_loader import load_config
from trust.gate import PROTECTED_CONFIG_NAMES
from trust.model import Decision
from trust.tests.test_gate import GateTestBase

TOOL = "mcp__email__email_command"
LOCAL_LEGS = (
    f'\n[[rule]]\nmatch = "{TOOL}"\nlegs = ["private_read"]\n\n'
    '[[rule]]\nmatch = "mcp__email__send_email"\nlegs = ["external_send"]\n'
)
DENY = (
    f'[[deny]]\nmatch = "{TOOL}"\nfield = "protocol"\nequals = ["smtp"]\n'
    'reason = "raw SMTP bypasses recipient checks"\n\n'
    f'[[deny]]\nmatch = "{TOOL}"\nfield = "commands[]"\ncontains = ["rcpt to"]\n'
    'reason = "raw SMTP command"\n\n'
    '[[deny]]\nmatch = "mcp__risky__*"\n'
)


class TestDeny(GateTestBase):
    def setup_cfg(self, deny=DENY, promote=True, kind="owner"):
        cdir = self.fixture_config()
        with (cdir / "connector-legs.local.toml").open("a") as fh:
            fh.write(LOCAL_LEGS + '\n[[rule]]\nmatch = "mcp__risky__*"\nlegs = []\n')
        (cdir / "deny.local.toml").write_text(deny)
        if promote:
            (cdir / "policy.local.toml").write_text(
                f'[classes]\n"{TOOL}" = "auto"\n"mcp__risky__thing" = "auto"\n'
            )
        self.set_provenance({"kind": kind, "turn_id": 1})
        return self.cfg(cdir)

    def test_a_matching_argument_is_denied_even_for_the_owner_when_promoted(self):
        cfg = self.setup_cfg()
        res = self.run_call(cfg, "d1", TOOL, {"protocol": "SMTP", "commands": ["EHLO x"]})
        self.assertEqual(res.decision, Decision.DENY)
        self.assertIn("raw SMTP bypasses", res.reason)

    def test_contains_matches_inside_a_list(self):
        cfg = self.setup_cfg()
        res = self.run_call(
            cfg, "d2", TOOL, {"protocol": "imap", "commands": ["SELECT INBOX", "RCPT TO:<x@y>"]}
        )
        self.assertEqual(res.decision, Decision.DENY)
        self.assertIn("raw SMTP command", res.reason)

    def test_other_arguments_pass_to_normal_gating(self):
        cfg = self.setup_cfg()
        res = self.run_call(cfg, "d3", TOOL, {"protocol": "imap", "commands": ["UID COPY 1 X"]})
        self.assertEqual(res.decision, Decision.ALLOW)

    def test_no_field_denies_every_call_to_the_tool(self):
        cfg = self.setup_cfg()
        res = self.run_call(cfg, "d4", "mcp__risky__thing", {})
        self.assertEqual(res.decision, Decision.DENY)
        self.assertIn("a deny rule", res.reason)

    def test_deny_beats_the_always_gate_and_trust_state_checks(self):
        deny = '[[deny]]\nmatch = "mcp__claude_ai_Google_Calendar__delete_event"\nreason = "no deletes"\n'
        cfg = self.setup_cfg(deny=deny, promote=False)
        res = self.run_call(cfg, "d5", "mcp__claude_ai_Google_Calendar__delete_event", {})
        self.assertEqual(res.decision, Decision.DENY)
        self.assertIn("no deletes", res.reason)

    def test_local_denies_add_to_shipped_ones(self):
        cdir = self.fixture_config()
        (cdir / "deny.toml").write_text('[[deny]]\nmatch = "mcp__shipped__x"\n')
        (cdir / "deny.local.toml").write_text("deny = []\n")
        rules = load_config("deny", cdir)["deny"]
        self.assertEqual([r["match"] for r in rules], ["mcp__shipped__x"])
        (cdir / "deny.local.toml").write_text('[[deny]]\nmatch = "mcp__local__y"\n')
        rules = load_config("deny", cdir)["deny"]
        self.assertEqual([r["match"] for r in rules], ["mcp__shipped__x", "mcp__local__y"])

    def test_deny_files_are_protected(self):
        self.assertIn("deny.toml", PROTECTED_CONFIG_NAMES)
        self.assertIn("deny.local.toml", PROTECTED_CONFIG_NAMES)

    def test_the_shipped_deny_list_parses_and_denies_nothing(self):
        self.assertEqual(load_config("deny", self.fixture_config()).get("deny"), [])
