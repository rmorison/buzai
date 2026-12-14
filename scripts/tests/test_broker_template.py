"""#64: the credential-broker template is a working MCP server that trust-classify can
read, and its example tool refuses anything off its allowlist."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.trust_classify import list_tools_stdio, suggest

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy" / "broker" / "broker_mcp.py"


class TestBrokerTemplate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "data").mkdir()
        (self.root / "data" / "ok.txt").write_text("allowed content")
        (self.root / "data" / "secret.txt").write_text("not on the list")
        self.env = {
            **os.environ,
            "BROKER_DATA_DIR": str(self.root / "data"),
            "BROKER_ALLOW": "ok.txt",
            "BROKER_AUDIT_LOG": str(self.root / "audit.jsonl"),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def converse(self, *msgs):
        proc = subprocess.run(
            [sys.executable, str(TEMPLATE)],
            input="".join(json.dumps(m) + "\n" for m in msgs),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
            check=True,
        )
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def call(self, i, name, args):
        return {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }

    def test_trust_classify_can_list_it(self):
        entry = {"command": sys.executable, "args": [str(TEMPLATE)], "env": self.env}
        tools = list_tools_stdio(entry, timeout=20)
        self.assertEqual([t.name for t in tools], ["read_allowed"])
        self.assertEqual(suggest(tools[0], "mcp__broker__"), "r")

    def test_allowlist_and_audit(self):
        replies = self.converse(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            self.call(2, "read_allowed", {"name": "ok.txt"}),
            self.call(3, "read_allowed", {"name": "secret.txt"}),
            self.call(4, "read_allowed", {"name": "../data/ok.txt"}),
            self.call(5, "nope", {}),
            {"jsonrpc": "2.0", "id": 6, "method": "bogus"},
        )
        by_id = {r["id"]: r for r in replies}
        self.assertEqual(len(replies), 6)  # the notification gets no reply
        self.assertEqual(by_id[2]["result"]["content"][0]["text"], "allowed content")
        for i in (3, 4, 5):
            self.assertTrue(by_id[i]["result"]["isError"], by_id[i])
        self.assertIn("error", by_id[6])
        log = [json.loads(x) for x in (self.root / "audit.jsonl").read_text().splitlines()]
        self.assertEqual([e["ok"] for e in log], [True, False, False])
        self.assertEqual(os.stat(self.root / "audit.jsonl").st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
