"""Change the standing trust policy from the owner's own terminal: the only writer.

`make trust-promote` / `make trust-demote` (and `make trust-levels`, which builds on this
module) are the one path by which `trust/config/policy.local.toml` changes without a hand
edit. The rule they serve: **the assistant proposes, the owner runs.** The assistant may
print one of these commands (`/trust-review` does); it never runs one, and the gate's
protected-config check stops a session from editing the policy files itself.

Because the printed command may have been written by a session that read something
hostile, the writer checks what it is told rather than trusting it. Whatever the command
line says, it refuses:

  - a class on the always-gate list, and any tool that currently belongs to one (moving
    `delete_event` into a "calendar reads" class would otherwise stop it asking);
  - a level other than auto / notify / review;
  - a tool with no connector-legs rule (the gate keeps asking for those regardless, so
    the write would be a silent no-op that only looks like a grant);
  - promoting a connector tool classified as a read whose name says it changes something
    (`send_message` falling under a connector's read wildcard): the classification is
    wrong, and a promotion would run a change as if it were a read.

Every refusal lives in `guard_change`, which `write_change` calls itself, so no caller can
write past it.

Writing. The stdlib reads TOML but cannot write it, and a full emitter would discard the
owner's comments. The file's shape is simple — a few flat tables of string values — so
`set_keys` edits it line by line: replace the key's line inside its table, or append to
the table, or append the table. The result is then parsed and compared with what the
change should produce, key for key; a layout the editor cannot handle safely (an inline
table, a dotted key) is refused before anything touches the disk. A timestamped backup
is kept, `make trust-check`'s validation runs on the written file, and a failure restores
the backup.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trust import classify, policy  # noqa: E402
from trust.config_loader import DEFAULT_CONFIG_DIR, load_config  # noqa: E402
from trust.model import Leg  # noqa: E402

LEVELS = (policy.REVIEW, policy.NOTIFY, policy.AUTO)
# How much a level lets through without asking, for "is this tighter?" comparisons.
LOOSENESS = {policy.REVIEW: 0, policy.NOTIFY: 1, policy.AUTO: 2}
LOCAL_POLICY = "policy.local.toml"
LEVELS_TABLE = "connector_levels"

# Class and tool names go on a command line the owner reads and into TOML keys; nothing
# outside this set is needed for either, and keeping it this narrow keeps both plain.
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
# Connector display names (`Google Calendar`) as recorded by trust-levels.
_DISPLAY = re.compile(r"^[A-Za-z0-9 _.-]+$")

# Words in a connector tool's name that mean it changes something. A tool is "named like a
# change" when its first word is one of _CHANGE_VERBS (`trash_file`, `complete-tasks`), or
# any word is one of _ALWAYS_CHANGE (`slack_send_message`, where a server word comes
# first). Reads such as `list_restore_events`, `get_draft` and `get_file_request` pass.
# A backstop for a wrong classification, not the classification itself.
_CHANGE_VERBS = frozenset(
    (
        "add append apply archive assign batch cancel complete copy create delete edit "
        "forward grant import insert invite label manage mark move patch post publish put "
        "remove rename reorder reply request reschedule respond restore send set share sign "
        "trash transform uncomplete unlabel unmark untrash update upload write"
    ).split()
)
_ALWAYS_CHANGE = frozenset(
    "delete forward grant invite post publish reply send share trash upload write".split()
)

PLAIN_LEVEL = {
    policy.AUTO: "will run without asking",
    policy.NOTIFY: "will run and tell you afterwards",
    policy.REVIEW: "will ask first",
}


class Refused(Exception):
    """A change the tool will not make. The message is for the owner, in plain words."""


@dataclass(frozen=True)
class Change:
    """What to write into policy.local.toml.

    classes_of: tool -> action class (only the tools whose class changes).
    classes: action class -> level.
    levels: connector display name -> trust-levels preset name (a record, not read by
        the gate).
    """

    classes_of: dict[str, str] = field(default_factory=dict)
    classes: dict[str, str] = field(default_factory=dict)
    levels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Configs:
    """The merged trust configs a change is checked against."""

    policy: dict
    legs: dict
    always_gate: set[str]

    @classmethod
    def load(cls, config_dir: Path) -> Configs:
        try:
            ag = load_config("always-gate", config_dir).get("classes", []) or []
            return cls(
                policy=load_config("policy", config_dir),
                legs=load_config("connector-legs", config_dir),
                always_gate=set(ag),
            )
        except tomllib.TOMLDecodeError as e:
            raise Refused(
                f"a trust config file is not valid TOML ({e}). Nothing was changed; "
                "make trust-check names the file."
            ) from e

    def class_of(self, tool: str) -> str:
        return policy.action_class(tool, self.policy)

    def level_of_class(self, cls: str) -> str:
        return policy.tier_for(cls, self.policy)

    def level_of_tool(self, tool: str) -> str:
        return self.level_of_class(self.class_of(tool))

    def is_mapped(self, tool: str) -> bool:
        return classify.is_mapped(tool, self.legs)

    def is_send(self, tool: str) -> bool:
        return Leg.EXTERNAL_SEND in classify.classify(tool, {}, self.legs)

    def members(self, cls: str, extra: Iterable[str] = ()) -> list[str]:
        """Every tool whose action class is `cls`, plus `extra` (tools being moved in)."""
        mapping = self.policy.get("classes_of", {}) or {}
        out = {tool for tool, c in mapping.items() if c == cls}
        if cls not in mapping and self.is_mapped(cls):
            out.add(cls)  # a tool with no classes_of entry is its own class
        out.update(extra)
        return sorted(out)


# --- names ----------------------------------------------------------------------------


def server_name(tool: str) -> str:
    """'mcp__claude_ai_Google_Calendar__list_events' -> 'Google Calendar'. Other MCP
    tools give their server token; built-in tools (Read, WebFetch) give themselves."""
    if tool.startswith("mcp__") and "__" in tool[5:]:
        server = tool[5:].split("__", 1)[0]
        server = server.removeprefix("claude_ai_")
        return server.replace("_", " ")
    return tool


def short_name(tool: str) -> str:
    """The tool's own name, without its server prefix."""
    return tool.rsplit("__", 1)[-1] if tool.startswith("mcp__") else tool


def looks_like_a_change(tool: str) -> bool:
    """True when a connector tool's name says it changes something. Only `mcp__` tools:
    built-ins like Write are local and classified on purpose."""
    if not tool.startswith("mcp__"):
        return False
    words = [w for w in re.split(r"[_-]+", short_name(tool).lower()) if w]
    return bool(words) and (words[0] in _CHANGE_VERBS or any(w in _ALWAYS_CHANGE for w in words))


# --- the refusals ---------------------------------------------------------------------


def _check_level(level: str) -> None:
    if level not in LEVELS:
        raise Refused(f"LEVEL must be one of auto, notify, review (got '{level}').")


def _check_name(kind: str, name: str) -> None:
    if not _NAME.match(name):
        raise Refused(
            f"{kind} '{name}' has characters this command does not accept "
            "(letters, digits, '_', '-', '.' only)."
        )


def guard_change(change: Change, cfg: Configs) -> None:
    """Refuse anything that loosens the always-gate list or promotes what the gate cannot
    reason about. Called by `write_change` itself, so every writer goes through it."""
    for cls, level in change.classes.items():
        _check_name("CLASS", cls)
        _check_level(level)
        if cls in cfg.always_gate:
            raise Refused(
                f"'{cls}' is on the always-gate list (money, deletes, share links, new "
                "recipients, granting access). Those ask every time by design and cannot "
                "be changed with this command."
            )
    for tool, cls in change.classes_of.items():
        _check_name("tool", tool)
        _check_name("CLASS", cls)
        if not cfg.is_mapped(tool):
            raise Refused(
                f"'{tool}' has no connector-legs classification, so the gate keeps asking "
                "for it whatever the policy says. Classify it in "
                "trust/config/connector-legs.local.toml first (docs/TUNING.md)."
            )
        current = cfg.class_of(tool)
        if current in cfg.always_gate:
            raise Refused(
                f"'{tool}' is in the always-gate class '{current}'. Moving it to another "
                "class would stop it asking, so this command will not."
            )
        if cls in cfg.always_gate:
            raise Refused(f"'{cls}' is on the always-gate list; tools are not moved into it.")
    for cls, level in change.classes.items():
        if level == policy.REVIEW:
            continue
        moved_in = [t for t, c in change.classes_of.items() if c == cls]
        stays = [t for t in cfg.members(cls) if change.classes_of.get(t, cls) == cls]
        for tool in sorted(set(moved_in) | set(stays)):
            if not cfg.is_send(tool) and looks_like_a_change(tool):
                raise Refused(
                    f"'{tool}' is classified as a read, but its name says it changes "
                    "something. Promoting it would let a change run as a read. Classify it "
                    "with external_send in trust/config/connector-legs.local.toml first."
                )
    for name, preset in change.levels.items():
        if not _DISPLAY.match(name) or not _NAME.match(preset):
            raise Refused(f"connector level '{name}' = '{preset}' is not a plain name.")


def plan(
    cls: str, level: str, tools: Iterable[str], cfg: Configs, *, demote: bool = False
) -> Change:
    """The change `make trust-promote` / `trust-demote` asks for, or Refused."""
    tools = [t for t in tools if t]
    if not cls:
        raise Refused("CLASS is required, e.g. CLASS=google_calendar_read.")
    _check_name("CLASS", cls)
    _check_level(level)
    for tool in tools:
        _check_name("tool", tool)
    if demote and level == policy.AUTO:
        raise Refused("trust-demote tightens; LEVEL=auto loosens. Use make trust-promote.")
    if cls in cfg.always_gate:
        if demote:
            raise Refused(f"'{cls}' is on the always-gate list: it already asks every time.")
        raise Refused(
            f"'{cls}' is on the always-gate list (money, deletes, share links, new "
            "recipients, granting access). Those ask every time by design and cannot be "
            "promoted."
        )
    members = cfg.members(cls, tools)
    if not members:
        raise Refused(
            f"No tool uses the class '{cls}', so this would change nothing. Name the tools "
            "to put in it: TOOLS=a,b,c."
        )
    if demote:
        for tool in members:
            current = cfg.level_of_tool(tool) if tool in tools else cfg.level_of_class(cls)
            if LOOSENESS[level] > LOOSENESS[current]:
                raise Refused(
                    f"'{tool}' is at {current} now; {level} would loosen it. "
                    "trust-demote only tightens — use make trust-promote."
                )
    moves = {t: cls for t in tools if cfg.class_of(t) != cls}
    change = Change(classes_of=moves, classes={cls: level})
    guard_change(change, cfg)
    return change


# --- plain language -------------------------------------------------------------------


def _join(names: list[str], limit: int = 6) -> str:
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def describe(change: Change, cfg: Configs) -> list[str]:
    """What the change does, in the owner's words: per connector, reads and changes."""
    lines: list[str] = []
    servers: set[str] = set(change.levels)
    for cls, level in change.classes.items():
        moved_in = [t for t, c in change.classes_of.items() if c == cls]
        members = cfg.members(cls, moved_in)
        groups: dict[tuple[str, bool], list[str]] = {}
        for tool in members:
            if tool.startswith("mcp__"):
                servers.add(server_name(tool))
            groups.setdefault((server_name(tool), cfg.is_send(tool)), []).append(short_name(tool))
        for (server, send), names in sorted(groups.items()):
            kind = "changes others can see" if send else "reads"
            lines.append(f"{server} {kind} ({_join(names)}) {PLAIN_LEVEL[level]}.")
            if send and level != policy.REVIEW:
                lines.append("  A send to someone not on your known-recipients list still asks.")
        for tool in moved_in:
            old = cfg.class_of(tool)
            if old != tool:
                lines.append(f"  {short_name(tool)} moves out of the class '{old}'.")
    others = f"other {', '.join(sorted(servers))} tools, and " if servers else ""
    lines.append(
        f"Still asks: {others}everything on the always-gate list (deletes, share links, "
        "money, new recipients, granting access)."
    )
    return lines


# --- the writer -----------------------------------------------------------------------

_HEADER = re.compile(r"^\s*\[\s*([A-Za-z0-9_.-]+)\s*\]\s*(?:#.*)?$")


def _key_pattern(key: str) -> re.Pattern[str]:
    forms = [f'"{re.escape(key)}"', f"'{re.escape(key)}'"]
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        forms.append(re.escape(key))
    return re.compile(rf"^\s*(?:{'|'.join(forms)})\s*=")


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_keys(text: str, table: str, items: dict[str, str]) -> str:
    """Return `text` with `[table]` holding each key = value. Pure.

    A key already in the table has its line replaced; a new key is appended after the
    table's last non-blank line; a missing table is appended at the end. Everything else
    — other tables, comments, blank lines — is left exactly as it was."""
    if not items:
        return text
    lines = text.splitlines()
    start = next(
        (i for i, ln in enumerate(lines) if (m := _HEADER.match(ln)) and m.group(1) == table),
        None,
    )
    rendered = {k: f"{_toml_str(k)} = {_toml_str(v)}" for k, v in items.items()}
    if start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        lines.append(f"[{table}]")
        lines.extend(rendered.values())
        return "\n".join(lines) + "\n"
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
        len(lines),
    )
    pending = dict(rendered)
    for i in range(start + 1, end):
        for key in list(pending):
            if _key_pattern(key).match(lines[i]):
                lines[i] = pending.pop(key)
                break
    if pending:
        last = start
        for i in range(start + 1, end):
            if lines[i].strip():
                last = i
        lines[last + 1 : last + 1] = list(pending.values())
    return "\n".join(lines) + "\n"


_NEW_FILE_HEADER = """\
# Your trust policy overrides, layered over policy.toml. Written by make trust-promote,
# make trust-demote and make trust-levels; hand edits and comments are kept.
"""

_LEVELS_COMMENT = (
    "# Set by make trust-levels: the level chosen per connector. A record only; the gate\n"
    "# reads [classes_of] and [classes].\n"
)


def render(old_text: str, change: Change) -> str:
    """The new policy.local.toml text for `change`. Pure."""
    text = old_text if old_text.strip() else _NEW_FILE_HEADER
    text = set_keys(text, "classes_of", change.classes_of)
    text = set_keys(text, "classes", change.classes)
    if change.levels:
        if not any(
            (m := _HEADER.match(ln)) and m.group(1) == LEVELS_TABLE for ln in text.splitlines()
        ):
            text = text.rstrip("\n") + "\n\n" + _LEVELS_COMMENT + f"[{LEVELS_TABLE}]\n"
        text = set_keys(text, LEVELS_TABLE, change.levels)
    return text


def _expected(old: dict, change: Change) -> dict:
    out = copy.deepcopy(old)
    for table, items in (
        ("classes_of", change.classes_of),
        ("classes", change.classes),
        (LEVELS_TABLE, change.levels),
    ):
        if items:
            out.setdefault(table, {}).update(items)
    return out


def _parse(text: str, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise Refused(f"{what} is not valid TOML ({e}). Nothing was changed.") from e


def default_validate(config_dir: Path) -> bool:
    """`make trust-check`'s checks (minus the live connector diff, which needs `claude`)."""
    from scripts.trust_check import check, default_self_test_runner

    return check(config_dir, default_self_test_runner) == 0


def always_gate_problems(config_dir: Path) -> list[str]:
    """Shipped hard-gate bindings (policy.toml [classes_of] -> an always-gate class) that
    the merged config no longer honors. Should always be empty after a write."""
    cfg = Configs.load(config_dir)
    base_path = config_dir / "policy.toml"
    base = tomllib.loads(base_path.read_text()) if base_path.exists() else {}
    problems = []
    for tool, cls in (base.get("classes_of", {}) or {}).items():
        if cls in cfg.always_gate and cfg.class_of(tool) not in cfg.always_gate:
            problems.append(f"'{tool}' is no longer in the always-gate class '{cls}'")
    return problems


def write_change(
    config_dir: Path,
    change: Change,
    validate: Callable[[Path], bool] = default_validate,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> str:
    """Write `change` into policy.local.toml. Returns a one-line outcome; raises Refused.

    The backup is named `policy.bak-<time>.local.toml` so the gitignore's `*.local.toml`
    covers it (a backup must never be one `git add` from the public remote) and the
    loader, which reads only `policy.local.toml`, never picks it up."""
    config_dir = Path(config_dir)
    guard_change(change, Configs.load(config_dir))
    path = config_dir / LOCAL_POLICY
    old_text = path.read_text() if path.exists() else ""
    old = _parse(old_text, LOCAL_POLICY)
    new_text = render(old_text, change)
    if new_text == old_text:
        return "already set — nothing to change."
    try:
        edited = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        edited = None
    if edited != _expected(old, change):
        raise Refused(
            f"{LOCAL_POLICY} has a layout this command cannot edit safely (an inline table "
            "or a dotted key). Nothing was changed; edit it by hand (docs/TUNING.md)."
        )
    backup = None
    if path.exists():
        backup = config_dir / f"policy.bak-{now().strftime('%Y%m%dT%H%M%S')}.local.toml"
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(new_text)
    os.replace(tmp, path)
    problems = always_gate_problems(config_dir)
    if problems or not validate(config_dir):
        if backup is not None:
            shutil.copy2(backup, path)
        else:
            path.unlink()
        detail = "; ".join(problems) or "make trust-check failed (output above)"
        raise Refused(f"the written policy did not validate ({detail}). It was put back.")
    kept = f" Previous version kept as {backup.name}." if backup else ""
    return f"wrote {path.name} and make trust-check passed.{kept}"


# --- command line ---------------------------------------------------------------------


def confirm(prompt: str, *, yes: bool, is_tty: bool, ask: Callable[[str], str]) -> bool:
    """Yes when YES=1 was given or the owner answers y at a terminal. With neither, the
    change is refused: a promotion is never applied unattended."""
    if yes:
        return True
    if not is_tty:
        raise Refused("this needs a yes at a terminal. Run it yourself, or add YES=1.")
    return ask(prompt).strip().lower() in ("y", "yes")


def run(
    action: str,
    cls: str,
    level: str,
    tools: list[str],
    *,
    yes: bool = False,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    is_tty: bool = False,
    ask: Callable[[str], str] = input,
    validate: Callable[[Path], bool] = default_validate,
    out: Callable[[str], None] = print,
) -> int:
    demote = action == "demote"
    try:
        cfg = Configs.load(Path(config_dir))
        change = plan(cls, level, tools, cfg, demote=demote)
        for line in describe(change, cfg):
            out(line)
        if not demote and not confirm("Apply this change? [y/N] ", yes=yes, is_tty=is_tty, ask=ask):
            out("Not changed.")
            return 1
        out(write_change(Path(config_dir), change, validate))
    except Refused as e:
        out(f"trust-{action}: refused — {e}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("action", choices=("promote", "demote"))
    p.add_argument("--class", dest="cls", default="")
    p.add_argument("--level", default="")
    p.add_argument("--tools", default="", help="comma-separated tool names")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    a = p.parse_args(argv)
    return run(
        a.action,
        a.cls.strip(),
        a.level.strip(),
        [t.strip() for t in a.tools.split(",") if t.strip()],
        yes=a.yes,
        config_dir=a.config_dir,
        is_tty=sys.stdin.isatty(),
    )


if __name__ == "__main__":
    raise SystemExit(main())
