"""`make trust-promote` / `trust-demote`: the only writer of policy.local.toml.

Issue #46. The assistant proposes, the owner runs. A printed command may come from a
session that read something hostile, so the writer refuses what it must never do —
whatever the command line says — and each refusal is pinned here. The writer itself
edits TOML by line (the stdlib cannot write TOML), so its round trip and its care for
the owner's existing content are pinned too.

Every test runs against a temp copy of the shipped config; the real trust/config is
never touched, and the trust-check validation is injected.
"""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts.trust_promote import (
    Change,
    Configs,
    Refused,
    describe,
    looks_like_a_change,
    plan,
    render,
    run,
    server_name,
    set_keys,
    write_change,
)
from trust.config_loader import DEFAULT_CONFIG_DIR
from trust.gate import GateConfig, gate
from trust.model import Decision

REPO_ROOT = Path(__file__).resolve().parents[2]
CAL = "mcp__claude_ai_Google_Calendar__"
OK = lambda _d: True  # noqa: E731 — validation passes
BAD = lambda _d: False  # noqa: E731 — validation fails


def shipped_config(root: Path) -> Path:
    """The tracked config files only: a deployed checkout's own *.local.toml must not leak
    into a test."""
    cdir = root / "config"
    cdir.mkdir()
    for p in DEFAULT_CONFIG_DIR.glob("*.toml"):
        if not p.name.endswith(".local.toml"):
            shutil.copy(p, cdir / p.name)
    return cdir


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cdir = shipped_config(self.root)
        self.local = self.cdir / "policy.local.toml"

    def tearDown(self):
        self._tmp.cleanup()

    def cfg(self) -> Configs:
        return Configs.load(self.cdir)

    def promote(self, cls, level, tools=(), **kw):
        lines: list[str] = []
        kw.setdefault("yes", True)
        kw.setdefault("validate", OK)
        rc = run("promote", cls, level, list(tools), config_dir=self.cdir, out=lines.append, **kw)
        return rc, "\n".join(lines)

    def demote(self, cls, level="review", tools=(), **kw):
        lines: list[str] = []
        kw.setdefault("validate", OK)
        rc = run("demote", cls, level, list(tools), config_dir=self.cdir, out=lines.append, **kw)
        return rc, "\n".join(lines)

    def parsed(self) -> dict:
        return tomllib.loads(self.local.read_text())


class TestSetKeys(unittest.TestCase):
    def test_replaces_a_key_inside_its_table_only(self):
        text = '[classes]\nfoo = "review"\n\n[other]\nfoo = "x"\n'
        out = set_keys(text, "classes", {"foo": "auto"})
        self.assertEqual(tomllib.loads(out), {"classes": {"foo": "auto"}, "other": {"foo": "x"}})

    def test_replaces_quoted_and_bare_forms(self):
        text = '[classes]\n\'a\' = "review"\n"b" = "review"\nc = "review"\n'
        out = set_keys(text, "classes", {"a": "auto", "b": "notify", "c": "auto"})
        self.assertEqual(tomllib.loads(out)["classes"], {"a": "auto", "b": "notify", "c": "auto"})

    def test_appends_to_an_existing_table_and_keeps_comments(self):
        text = '# mine\n[classes]\n# why\nfoo = "auto"\n\n[tail]\nx = "1"\n'
        out = set_keys(text, "classes", {"bar": "notify"})
        self.assertIn("# mine", out)
        self.assertIn("# why", out)
        parsed = tomllib.loads(out)
        self.assertEqual(parsed["classes"], {"foo": "auto", "bar": "notify"})
        self.assertEqual(parsed["tail"], {"x": "1"})

    def test_adds_a_missing_table(self):
        out = set_keys('[classes]\nfoo = "auto"\n', "classes_of", {"t": "c"})
        self.assertEqual(tomllib.loads(out)["classes_of"], {"t": "c"})

    def test_does_not_match_a_key_that_merely_starts_the_same(self):
        out = set_keys('[classes]\nfoo_bar = "auto"\n', "classes", {"foo": "review"})
        self.assertEqual(tomllib.loads(out)["classes"], {"foo_bar": "auto", "foo": "review"})


class TestTheWriter(ConfigTest):
    def test_round_trip_into_an_empty_file(self):
        change = Change(classes_of={f"{CAL}list_events": "cal_read"}, classes={"cal_read": "auto"})
        write_change(self.cdir, change, OK)
        self.assertEqual(
            self.parsed(),
            {"classes_of": {f"{CAL}list_events": "cal_read"}, "classes": {"cal_read": "auto"}},
        )

    def test_existing_content_and_comments_survive(self):
        self.local.write_text(
            '# my own notes\n[classes]\n# I trust this one\nsheet_append = "notify"\n\n'
            '[classes_of]\n"mcp__sheets__append" = "sheet_append"\n'
        )
        write_change(
            self.cdir,
            Change(classes_of={f"{CAL}list_events": "cal_read"}, classes={"cal_read": "auto"}),
            OK,
        )
        text = self.local.read_text()
        self.assertIn("# my own notes", text)
        self.assertIn("# I trust this one", text)
        self.assertEqual(
            self.parsed(),
            {
                "classes": {"sheet_append": "notify", "cal_read": "auto"},
                "classes_of": {
                    "mcp__sheets__append": "sheet_append",
                    f"{CAL}list_events": "cal_read",
                },
            },
        )

    def test_a_backup_is_kept_where_git_ignores_it(self):
        self.local.write_text('[classes]\nsheet_append = "notify"\n')
        fixed = lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)  # noqa: E731
        write_change(self.cdir, Change(classes={"Read": "review"}), OK, now=fixed)
        backup = self.cdir / "policy.bak-20260102T030405.local.toml"
        self.assertEqual(backup.read_text(), '[classes]\nsheet_append = "notify"\n')
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", f"trust/config/{backup.name}"],
            cwd=REPO_ROOT,
        )
        self.assertEqual(ignored.returncode, 0, "a backup must never be one git add from public")

    def test_failed_validation_restores_the_previous_file(self):
        before = '[classes]\nsheet_append = "notify"\n'
        self.local.write_text(before)
        with self.assertRaises(Refused):
            write_change(self.cdir, Change(classes={"Read": "review"}), BAD)
        self.assertEqual(self.local.read_text(), before)

    def test_failed_validation_removes_a_file_it_created(self):
        with self.assertRaises(Refused):
            write_change(self.cdir, Change(classes={"Read": "review"}), BAD)
        self.assertFalse(self.local.exists())

    def test_a_layout_it_cannot_edit_is_refused_untouched(self):
        before = 'classes = { Read = "auto" }\n'
        self.local.write_text(before)
        with self.assertRaises(Refused) as e:
            write_change(self.cdir, Change(classes={"Grep": "review"}), OK)
        self.assertIn("cannot edit safely", str(e.exception))
        self.assertEqual(self.local.read_text(), before)

    def test_invalid_existing_toml_is_refused_untouched(self):
        self.local.write_text("[classes\n")
        with self.assertRaises(Refused):
            write_change(self.cdir, Change(classes={"Grep": "review"}), OK)
        self.assertEqual(self.local.read_text(), "[classes\n")

    def test_writing_the_same_change_twice_changes_nothing(self):
        change = Change(classes={"Read": "review"})
        write_change(self.cdir, change, OK)
        text = self.local.read_text()
        self.assertIn("already set", write_change(self.cdir, change, BAD))
        self.assertEqual(self.local.read_text(), text)

    def test_levels_record_lands_in_its_own_table(self):
        text = render("", Change(classes={"Read": "auto"}, levels={"Google Calendar": "balanced"}))
        self.assertEqual(tomllib.loads(text)["connector_levels"], {"Google Calendar": "balanced"})
        self.assertIn("A record only", text)


class TestRefusals(ConfigTest):
    def assertRefused(self, rc_out, fragment):
        rc, out = rc_out
        self.assertEqual(rc, 1, out)
        self.assertIn("refused", out)
        self.assertIn(fragment, out)
        self.assertFalse(self.local.exists(), "a refusal must not write anything")

    def test_an_always_gate_class(self):
        for cls in ("delete", "share_link", "money_movement", "edit_trust_config", "Agent"):
            with self.subTest(cls=cls):
                self.assertRefused(self.promote(cls, "auto"), "always-gate")

    def test_an_always_gate_class_from_the_local_override(self):
        (self.cdir / "always-gate.local.toml").write_text('classes = ["cal_read"]\n')
        self.assertRefused(self.promote("cal_read", "auto", [f"{CAL}list_events"]), "always-gate")

    def test_moving_a_hard_gated_tool_out_of_its_class(self):
        # delete_event is bound to `delete` in policy.toml; remapping it into a read class
        # would silently stop it asking
        self.assertRefused(
            self.promote("cal_read", "auto", [f"{CAL}list_events", f"{CAL}delete_event"]),
            "always-gate class 'delete'",
        )

    def test_a_level_outside_the_three(self):
        for level in ("allow", "AUTO", "", "deny"):
            with self.subTest(level=level):
                self.assertRefused(self.promote("Read", level), "LEVEL must be one of")

    def test_an_unmapped_tool(self):
        self.assertRefused(
            self.promote("x_read", "auto", ["mcp__unknown_server__list_things"]),
            "no connector-legs classification",
        )

    def test_a_read_classified_tool_whose_name_says_it_changes_something(self):
        # Gmail's wildcard rule classifies every Gmail tool as a read; send_message is not
        self.assertRefused(
            self.promote("gmail_read", "auto", ["mcp__claude_ai_Gmail__send_message"]),
            "changes something",
        )

    def test_a_class_no_tool_uses(self):
        self.assertRefused(self.promote("nothing_here", "auto"), "No tool uses")

    def test_a_name_with_shell_or_toml_characters(self):
        self.assertRefused(self.promote('Read" = "auto', "auto"), "characters")

    def test_no_terminal_and_no_yes(self):
        self.assertRefused(
            self.promote("cal_read", "auto", [f"{CAL}list_events"], yes=False, is_tty=False),
            "yes at a terminal",
        )

    def test_the_owner_says_no(self):
        rc, out = self.promote(
            "cal_read", "auto", [f"{CAL}list_events"], yes=False, is_tty=True, ask=lambda _: "n"
        )
        self.assertEqual(rc, 1)
        self.assertIn("Not changed", out)
        self.assertFalse(self.local.exists())


class TestPromote(ConfigTest):
    def test_the_gate_follows_and_the_always_gate_still_asks(self):
        rc, out = self.promote(
            "cal_read",
            "auto",
            [f"{CAL}list_events", f"{CAL}get_event"],
            yes=False,
            is_tty=True,
            ask=lambda _: "y",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("Google Calendar reads (get_event, list_events) will run without asking", out)
        self.assertIn("Still asks", out)
        decisions = self._gate([f"{CAL}list_events", f"{CAL}delete_event", f"{CAL}create_event"])
        self.assertEqual(decisions, [Decision.ALLOW, Decision.ASK, Decision.ASK])

    def _gate(self, tools):
        root = self.root / "gate"
        prov = root / "provenance.json"
        root.mkdir()
        prov.write_text(json.dumps({"kind": "owner", "turn_id": 1}))
        os.environ["BUZAI_PROVENANCE_FILE"] = str(prov)
        try:
            out = []
            for i, tool in enumerate(tools):
                gc = GateConfig(
                    config_dir=self.cdir,
                    state_dir=str(root / "legstate"),
                    audit_dir=str(root / "audit"),
                )
                out.append(gate({"session_id": f"s{i}", "tool_name": tool}, gc).decision)
            return out
        finally:
            os.environ.pop("BUZAI_PROVENANCE_FILE", None)

    def test_sends_get_the_new_recipient_caveat(self):
        rc, out = self.promote("cal_send", "notify", [f"{CAL}create_event"])
        self.assertEqual(rc, 0, out)
        self.assertIn("changes others can see (create_event) will run and tell you afterwards", out)
        self.assertIn("known-recipients", out)


class TestDemote(ConfigTest):
    def test_tightens_without_asking(self):
        self.promote("cal_read", "auto", [f"{CAL}list_events"])
        rc, out = self.demote("cal_read", is_tty=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.parsed()["classes"]["cal_read"], "review")

    def test_refuses_to_loosen(self):
        rc, out = self.demote("Bash", "notify")
        self.assertEqual(rc, 1)
        self.assertIn("only tightens", out)
        rc, out = self.demote("Read", "auto")
        self.assertEqual(rc, 1)
        self.assertFalse(self.local.exists())

    def test_refuses_to_loosen_a_tool_moved_in(self):
        self.promote("cal_read", "notify", [f"{CAL}list_events"])
        rc, out = self.demote("cal_read", "notify", [f"{CAL}get_event"])
        self.assertEqual(rc, 1)
        self.assertIn("get_event", out)

    def test_an_always_gate_class_already_asks(self):
        rc, out = self.demote("delete")
        self.assertEqual(rc, 1)
        self.assertIn("already asks", out)


class TestNames(unittest.TestCase):
    def test_server_name(self):
        self.assertEqual(server_name(f"{CAL}list_events"), "Google Calendar")
        self.assertEqual(server_name("mcp__sheets__append"), "sheets")
        self.assertEqual(server_name("WebFetch"), "WebFetch")

    def test_change_words(self):
        for tool in ("send_message", "trash_file", "complete-tasks", "forward", "update_doc"):
            self.assertTrue(looks_like_a_change(f"mcp__claude_ai_X__{tool}"), tool)
        for tool in ("list_shared_links", "get_file_request", "search_threads", "find-tasks"):
            self.assertFalse(looks_like_a_change(f"mcp__claude_ai_X__{tool}"), tool)
        self.assertFalse(looks_like_a_change("Write"))  # built-ins are classified on purpose

    def test_describe_names_what_still_asks(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Configs.load(shipped_config(Path(d)))
            change = plan("cal_read", "auto", [f"{CAL}list_events"], cfg)
            text = "\n".join(describe(change, cfg))
        self.assertIn("Still asks: other Google Calendar tools", text)


if __name__ == "__main__":
    unittest.main()
