"""#63: make trust-classify — list a local server's tools, classify each, write rules the
gate applies, and let trust-levels offer the server."""

import json
import sys
import textwrap
import unittest

from scripts.tests.test_trust_levels import LevelsTest
from scripts.tests.test_trust_promote import OK
from scripts.trust_classify import (
    Decision as Pick,
)
from scripts.trust_classify import (
    Tool,
    expand,
    list_tools_stdio,
    render_block,
    replace_block,
    run,
    server_configs,
    suggest,
    tools_from_text,
)
from scripts.trust_levels import change_for, connectors
from scripts.trust_promote import Refused, write_change
from trust.model import Decision

P = "mcp__mail__"

FAKE_SERVER = textwrap.dedent(
    """
    import json, sys
    TOOLS = [
        {"name": "list_messages", "description": "List mail.\\nMore.",
         "annotations": {"readOnlyHint": True}},
        {"name": "send_mail", "description": "Send mail."},
        {"name": "purge", "annotations": {"destructiveHint": True}},
    ]
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
        elif msg["method"] == "tools/list":
            page = (msg.get("params") or {}).get("cursor")
            result = {"tools": TOOLS[2:]} if page else {"tools": TOOLS[:2], "nextCursor": "p2"}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    """
)


class TestDiscovery(LevelsTest):
    def test_a_stdio_server_lists_its_tools_across_pages(self):
        script = self.root / "fake_mcp.py"
        script.write_text(FAKE_SERVER)
        tools = list_tools_stdio({"command": sys.executable, "args": [str(script)]}, timeout=20)
        self.assertEqual([t.name for t in tools], ["list_messages", "send_mail", "purge"])
        self.assertTrue(tools[0].read_only)
        self.assertEqual(tools[0].description, "List mail.")
        self.assertTrue(tools[2].destructive)

    def test_a_server_that_wont_start_or_answer_is_refused(self):
        with self.assertRaises(Refused):
            list_tools_stdio({"command": str(self.root / "nope")})
        with self.assertRaises(Refused):
            list_tools_stdio({"command": sys.executable, "args": ["-c", "pass"]}, timeout=5)
        with self.assertRaises(Refused):
            list_tools_stdio({"type": "http", "url": "https://example.com/mcp"})

    def test_tools_files(self):
        listed = json.dumps({"tools": [{"name": "a"}, {"name": "b", "annotations": {}}]})
        self.assertEqual([t.name for t in tools_from_text(listed, P)], ["a", "b"])
        wrapped = json.dumps({"result": {"tools": [{"name": "c"}]}})
        self.assertEqual([t.name for t in tools_from_text(wrapped, P)], ["c"])
        lines = f"{P}get_x\n\n{P}send_y\n"
        self.assertEqual([t.name for t in tools_from_text(lines, P)], ["get_x", "send_y"])

    def test_server_configs_layer_user_project_local(self):
        home, cwd = self.root / "home", self.root / "proj"
        home.mkdir()
        cwd.mkdir()
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {"a": {"command": "user-a"}, "b": {"command": "user-b"}},
                    "projects": {str(cwd): {"mcpServers": {"b": {"command": "local-b"}}}},
                }
            )
        )
        (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": {"a": {"command": "proj-a"}}}))
        got = server_configs(cwd, home)
        self.assertEqual(got["a"]["command"], "proj-a")
        self.assertEqual(got["b"]["command"], "local-b")

    def test_expand(self):
        self.assertEqual(expand("${A}/${B:-dflt}/${C}", {"A": "x"}), "x/dflt/")


class TestSuggest(unittest.TestCase):
    def test_annotations_then_names(self):
        self.assertEqual(suggest(Tool("anything", destructive=True), P), "a")
        self.assertEqual(suggest(Tool("send_mail", read_only=True), P), "r")
        self.assertEqual(suggest(Tool("send_mail"), P), "c")
        self.assertEqual(suggest(Tool("get_mail"), P), "r")


PICKS = [
    Pick("list_messages", "r"),
    Pick("send_mail", "s", ("recipients[].address",)),
    Pick("raw_command", "t"),
    Pick("nudge", "n"),
    Pick("touch_flags", "c"),
    Pick("purge", "a"),
]


class TestRulesTheGateApplies(LevelsTest):
    def write(self, untrusted=True, picks=PICKS):
        block = render_block("mail", P, untrusted, picks)
        path = self.cdir / "connector-legs.local.toml"
        path.write_text(replace_block(path.read_text() if path.exists() else "", "mail", block))

    def test_reads_sends_and_always_ask(self):
        self.write()
        self.assertEqual(self.decide(f"{P}list_messages"), Decision.ASK)  # strict default
        conns = connectors(self.cfg())
        mail = next(c for c in conns if c.display == "mail")
        self.assertEqual(mail.reads, [f"{P}list_messages"])
        self.assertIn(f"{P}purge", mail.always_asks)
        write_change(self.cdir, change_for({"mail": "relaxed"}, conns), OK)
        self.assertEqual(self.decide(f"{P}list_messages"), Decision.ALLOW)
        self.assertEqual(self.decide(f"{P}touch_flags"), Decision.ALLOW)  # notify runs
        stranger = {"recipients": [{"address": "x@example.com"}]}
        self.assertEqual(self.decide(f"{P}send_mail", stranger), Decision.ASK)
        self.assertEqual(self.decide(f"{P}send_mail", {}), Decision.ASK)  # names nobody
        self.assertEqual(self.decide(f"{P}raw_command", {}), Decision.ASK)
        self.assertEqual(self.decide(f"{P}nudge", {}), Decision.ASK)
        self.assertEqual(self.decide(f"{P}purge", {}), Decision.ASK)

    def test_rewriting_replaces_the_servers_block_and_keeps_the_rest(self):
        path = self.cdir / "connector-legs.local.toml"
        path.write_text('# mine\n[[rule]]\nmatch = "mcp__other__*"\nlegs = []\n')
        self.write()
        self.write(picks=[Pick("list_messages", "r")])
        text = path.read_text()
        self.assertEqual(text.count("# >>> trust-classify: mail"), 1)
        self.assertNotIn("purge", text)
        self.assertIn('match = "mcp__other__*"', text)

    def test_cannot_loosen_a_claude_ai_connector(self):
        block = render_block(
            "claude_ai_Gmail", "mcp__claude_ai_Gmail__", False, [Pick("send_message", "r")]
        )
        (self.cdir / "connector-legs.local.toml").write_text(block)
        self.assertTrue(self.cfg().is_send("mcp__claude_ai_Gmail__send_message"))


class TestTheConversation(LevelsTest):
    def session(self, answers, **kw):
        lines: list[str] = []
        it = iter(answers)
        rc = run(
            config_dir=self.cdir,
            cwd=self.root,
            home=self.root,
            is_tty=True,
            ask=lambda _p: next(it),
            out=lines.append,
            validate=OK,
            **kw,
        )
        return rc, "\n".join(lines)

    def tools_file(self):
        f = self.root / "tools.json"
        f.write_text(
            json.dumps(
                {
                    "tools": [
                        {"name": "list_messages", "annotations": {"readOnlyHint": True}},
                        {"name": "send_mail"},
                        {"name": "purge", "annotations": {"destructiveHint": True}},
                    ]
                }
            )
        )
        return str(f)

    def test_suggestions_with_enter_then_write(self):
        # untrusted: Enter (yes); three tools on Enter; send_mail suggested c, kept; write y
        rc, out = self.session(["", "", "", "", "y"], server="mail", tools_file=self.tools_file())
        self.assertEqual(rc, 0, out)
        self.assertIn("make trust-levels", out)
        text = (self.cdir / "connector-legs.local.toml").read_text()
        self.assertIn("ingests_untrusted = true", text)
        self.assertIn('read_tools = ["list_messages"]', text)
        self.assertIn("always_ask = true", text)

    def test_a_send_with_a_field_path(self):
        answers = ["n", "", "s", "to, recipients[].address", "", "y"]
        rc, out = self.session(answers, server="mail", tools_file=self.tools_file())
        self.assertEqual(rc, 0, out)
        text = (self.cdir / "connector-legs.local.toml").read_text()
        self.assertIn('recipient_fields = ["to", "recipients[].address"]', text)
        self.assertNotIn("ingests_untrusted", text)

    def test_declining_writes_nothing(self):
        rc, _ = self.session(["", "", "", "", "n"], server="mail", tools_file=self.tools_file())
        self.assertEqual(rc, 0)
        self.assertFalse((self.cdir / "connector-legs.local.toml").exists())

    def test_refuses_without_a_terminal(self):
        lines: list[str] = []
        rc = run(config_dir=self.cdir, is_tty=False, out=lines.append)
        self.assertEqual(rc, 1)
        self.assertIn("terminal", "\n".join(lines))

    def test_a_failed_validation_puts_the_file_back(self):
        path = self.cdir / "connector-legs.local.toml"
        path.write_text("# mine\n")
        lines: list[str] = []
        it = iter(["", "", "", "", "y"])
        rc = run(
            server="mail",
            tools_file=self.tools_file(),
            config_dir=self.cdir,
            cwd=self.root,
            home=self.root,
            is_tty=True,
            ask=lambda _p: next(it),
            out=lines.append,
            validate=lambda _d: False,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(path.read_text(), "# mine\n")


if __name__ == "__main__":
    unittest.main()
