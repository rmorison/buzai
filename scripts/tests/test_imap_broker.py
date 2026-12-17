"""#87: the IMAP broker only ever reads, only from allowed folders, and never shows the
password. Driven over stdio against a small fake IMAP server that logs each command."""

import json
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from scripts.trust_classify import list_tools_stdio, suggest

BROKER = Path(__file__).resolve().parents[2] / "deploy" / "broker" / "imap_mcp.py"
PASSWORD = 'p"w\\ 1'
PLAIN = (
    b"From: Ana <ana@example.com>\r\nTo: me@example.com\r\nSubject: Hello\r\n"
    b"Date: Thu, 17 Dec 2026 09:00:00 +0000\r\n\r\n" + b"word " * 5000
)
HTML = (
    b"From: Bo <bo@example.com>\r\nSubject: =?utf-8?q?Caf=C3=A9?=\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n--b\r\nContent-Type: text/html\r\n\r\n'
    b'<style>x{}</style><p>Hi <a href="https://example.com/x">there</a></p><script>no()</script>'
    b"\r\n--b\r\nContent-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="inv.pdf"\r\n\r\nx\r\n--b--\r\n'
)
MAIL = {1: PLAIN, 2: HTML}

# Plain TCP stands in for TLS here; the TLS settings are asserted on their way through.
WRAPPER = """
import imaplib, runpy, ssl, sys
class Plain(imaplib.IMAP4):
    def __init__(self, host, port, *, ssl_context, timeout):
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        super().__init__(host, port, timeout)
imaplib.IMAP4_SSL = Plain
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class FakeImap(socketserver.StreamRequestHandler):
    def send(self, data: bytes) -> None:
        self.wfile.write(data + b"\r\n")

    def handle(self) -> None:
        self.send(b"* OK ready")
        while line := self.rfile.readline():
            tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
            self.server.seen.append(rest.decode())  # type: ignore[attr-defined]
            words = rest.split(b" ")
            verb = b" ".join(words[:2]).upper() if words[0] == b"UID" else words[0].upper()
            if verb == b"CAPABILITY":
                self.send(b"* CAPABILITY IMAP4REV1")
            elif verb == b"LIST":
                self.send(b'* LIST (\\HasNoChildren) "/" INBOX')
                self.send(b'* LIST (\\Noselect) "/" Parent')
                self.send(b'* LIST () "/" "Old \\"x\\" mail"')
            elif verb == b"EXAMINE":
                self.send(b"* 2 EXISTS")
            elif verb == b"UID SEARCH":
                self.send(b"* SEARCH 1 2")
            elif verb == b"UID FETCH":
                for uid in map(int, words[2].split(b",")):
                    if uid in MAIL:
                        raw = MAIL[uid]
                        self.send(b"* %d FETCH (UID %d FLAGS () BODY[] {%d}" % (uid, uid, len(raw)))
                        self.wfile.write(raw)
                        self.send(b")")
            elif verb == b"LOGOUT":
                self.send(b"* BYE")
            self.send(tag + b" OK done")


class TestImapBroker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeImap)
        self.server.daemon_threads = True
        self.server.seen = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        (self.home / ".secrets").mkdir()
        (self.home / ".secrets" / "imap-password").write_text(PASSWORD + "\n")
        self.folders(["INBOX"])
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BROKER_")}
        self.env["HOME"] = str(self.home)

    def folders(self, names):
        host, port = self.server.server_address
        (self.home / "imap.json").write_text(
            json.dumps({"host": host, "port": port, "user": "me", "folders": names})
        )

    def run_broker(self, *argv, stdin=""):
        return subprocess.run(
            [sys.executable, "-c", WRAPPER, str(BROKER), *argv],
            input=stdin,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )

    def call(self, tool, **args):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        msg["params"] = {"name": tool, "arguments": args}
        proc = self.run_broker(stdin=json.dumps(msg) + "\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(PASSWORD, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)["result"]
        return result["content"][0]["text"], bool(result.get("isError"))

    def test_classifies_as_three_reads(self):
        entry = {"command": sys.executable, "args": [str(BROKER)], "env": self.env}
        tools = list_tools_stdio(entry, timeout=20)
        self.assertEqual(
            [t.name for t in tools], ["list_folders", "search_messages", "read_message"]
        )
        self.assertEqual({suggest(t, "mcp__mail__") for t in tools}, {"r"})

    def test_only_reading_commands_are_sent(self):
        self.folders(["*"])
        self.call("list_folders")
        self.call("search_messages", sender="ana", since="2026-01-31", unread=True, limit=5)
        self.call("read_message", uid=1, folder='Old "x" mail')
        seen = self.server.seen
        allowed = r"(CAPABILITY|LOGIN|LIST|EXAMINE|UID SEARCH|UID FETCH|LOGOUT)\b"
        for command in seen:
            self.assertRegex(command, f"^{allowed}")
            if "BODY" in command:
                self.assertIn("BODY.PEEK[", command)
        self.assertIn('UID SEARCH FROM "ana" SINCE 31-Jan-2026 UNSEEN', seen)
        self.assertIn('EXAMINE "Old \\"x\\" mail"', seen)

    def test_search_lists_newest_first(self):
        text, error = self.call("search_messages")
        self.assertFalse(error, text)
        self.assertRegex(text, re.compile(r"2 match.*uid 2 \[unread\].*Café.*uid 1 ", re.DOTALL))

    def test_search_text_is_quoted_and_utf8_is_declared(self):
        self.call("search_messages", subject='x" ALL \\')
        self.call("search_messages", text="café")
        self.assertIn('UID SEARCH SUBJECT "x\\" ALL \\\\"', self.server.seen)
        self.assertIn('UID SEARCH CHARSET UTF-8 TEXT "café"', self.server.seen)

    def test_reads_html_and_names_attachments(self):
        text, error = self.call("read_message", uid=2)
        self.assertFalse(error, text)
        self.assertIn("Hi there <https://example.com/x>", text)
        self.assertIn("inv.pdf (application/pdf)", text)
        self.assertNotIn("no()", text)

    def test_long_bodies_come_in_pages(self):
        self.assertIn("continue with offset=20000", self.call("read_message", uid=1)[0])
        self.assertNotIn("continue with", self.call("read_message", uid=1, offset=20000)[0])

    def test_bad_arguments_never_reach_the_server(self):
        for tool, args in [
            ("search_messages", {"subject": "a\r\nX DELETE INBOX"}),
            ("search_messages", {"sender": ""}),
            ("search_messages", {"since": "yesterday"}),
            ("search_messages", {"limit": 5000}),
            ("read_message", {"uid": "1:*"}),
            ("read_message", {"uid": True}),
            ("read_message", {"uid": 1, "command": "STORE"}),
            ("read_allowed", {"name": "x"}),
        ]:
            with self.subTest(args=args):
                self.assertTrue(self.call(tool, **args)[1])
        self.assertEqual(self.server.seen, [])

    def test_folders_off_the_list_are_never_opened(self):
        for folder in ('Old "x" mail', "INBOX/Sub", "x\r\ny"):
            self.assertTrue(self.call("read_message", uid=1, folder=folder)[1])
        self.assertFalse([c for c in self.server.seen if c.startswith(("EXAMINE", "SELECT"))])
        self.assertEqual(self.call("list_folders"), ("INBOX", False))

    def test_check(self):
        self.assertIn("readable folders: INBOX", self.run_broker("--check").stdout)
        self.folders(["Nope"])
        self.assertEqual(self.run_broker("--check").returncode, 1)


if __name__ == "__main__":
    unittest.main()
