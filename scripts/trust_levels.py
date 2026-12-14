"""Pick a trust level per connector: `make trust-levels` (and the optional setup step).

Three levels, computed from each tool's legs in connector-legs.toml:

  strict    everything asks (the shipped default).
  balanced  reads run without asking; changes others can see still ask.
  relaxed   reads run without asking; changes others can see run and tell you
            afterwards (notify). A send to someone not on your known-recipients list
            still asks.

A "read" is a tool with no external_send leg, taken from the connector's `read_tools`
list; a "change" is a tool with an explicit external_send rule. The legs cannot tell a
private write from a send to others — every mutation of shared state is external_send
by the catalog's own rubric — so relaxed stops at notify rather than auto for those.

Local MCP servers appear here once `make trust-classify` has classified them.

Managed connectors live on the claude.ai account, so which ones are connected cannot be
read from disk. The loop offers every connector that has a preset and lets the owner
pick, skip with Enter, or keep what was chosen before; `?` prints, tool by tool, what each
level would let that connector do, then asks again. Always-gate tools (deletes, share
links) are left alone at every level, and the writer refuses anything else that would
touch them.

Re-runnable: choices are recorded in policy.local.toml's [connector_levels] table and
shown as the current level next time; writing the same level again changes nothing.
"""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.trust_promote import (  # noqa: E402
    LEVELS_TABLE,
    PLAIN_LEVEL,
    Change,
    Configs,
    Refused,
    confirm,
    default_validate,
    looks_like_a_change,
    write_change,
)
from trust import classify, policy  # noqa: E402
from trust.config_loader import DEFAULT_CONFIG_DIR, LOCAL_MARK, load_config  # noqa: E402

MANAGED_PREFIX = "mcp__claude_ai_"

# level -> (reads, changes)
PRESETS = {
    "strict": (policy.REVIEW, policy.REVIEW),
    "balanced": (policy.AUTO, policy.REVIEW),
    "relaxed": (policy.AUTO, policy.NOTIFY),
}
_KEYS = {"s": "strict", "b": "balanced", "r": "relaxed"}
_HELP = ("?", "h")


@dataclass
class Connector:
    """One managed connector with a preset, and its tools sorted by what they do."""

    display: str  # "Google Calendar"
    slug: str  # "google_calendar" — the class-name stem
    prefix: str  # "mcp__claude_ai_Google_Calendar__"
    reads: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    always_asks: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # read_tools whose name says "change"
    # tools already in a class no level wrote (Gmail sends → send_email): a level must
    # not remap them, or that class's own gate (a send with no visible recipient) is lost
    own_class: dict[str, list[str]] = field(default_factory=dict)

    @property
    def read_class(self) -> str:
        return f"{self.slug}_read"

    @property
    def change_class(self) -> str:
        return f"{self.slug}_send"


def connectors(cfg: Configs) -> list[Connector]:
    """Every managed connector with a wildcard preset rule, in catalog order. Pure."""
    rules = [r for r in cfg.legs.get("rule", []) or [] if isinstance(r, dict)]
    out: list[Connector] = []
    for rule in rules:
        match = rule.get("match", "")
        if not match.startswith("mcp__") or not match.endswith("__*"):
            continue
        managed = match.startswith(MANAGED_PREFIX)
        # A preset is a shipped claude.ai wildcard rule, or a local server's wildcard rule
        # with a read_tools list (what make trust-classify writes). A local rule over a
        # claude.ai connector only adds legs to its preset; it isn't one itself.
        if managed == bool(rule.get(LOCAL_MARK)) or (not managed and "read_tools" not in rule):
            continue
        prefix = match[:-1]
        if managed:
            token = prefix[len(MANAGED_PREFIX) : -2]
            conn = Connector(token.replace("_", " "), token.lower(), prefix)
        else:
            token = prefix[len("mcp__") : -2]
            conn = Connector(token, token.lower().replace("-", "_"), prefix)
        names = [prefix + t for t in rule.get("read_tools", []) or []]
        names += [
            r["match"]
            for r in rules
            if r.get("match", "").startswith(prefix) and not r["match"].endswith("*")
        ]
        for tool in dict.fromkeys(names):
            cls = cfg.class_of(tool)
            if cls in cfg.always_gate or any(
                v is True for v in classify.rule_values(tool, cfg.legs, "always_ask")
            ):
                conn.always_asks.append(tool)
            elif cls not in (tool, conn.read_class, conn.change_class):
                conn.own_class.setdefault(cls, []).append(tool)
            elif cfg.is_send(tool):
                conn.changes.append(tool)
            elif looks_like_a_change(tool):
                conn.skipped.append(tool)
            else:
                conn.reads.append(tool)
        out.append(conn)
    return out


def change_for(choices: dict[str, str], conns: list[Connector]) -> Change:
    """The policy change for the chosen levels ({display name: level}). Pure."""
    classes_of: dict[str, str] = {}
    classes: dict[str, str] = {}
    levels: dict[str, str] = {}
    for conn in conns:
        level = choices.get(conn.display)
        if level is None:
            continue
        reads, changes = PRESETS[level]
        for tools, cls, lvl in (
            (conn.reads, conn.read_class, reads),
            (conn.changes, conn.change_class, changes),
        ):
            if tools:
                classes_of.update(dict.fromkeys(tools, cls))
                classes[cls] = lvl
        levels[conn.display] = level
    return Change(classes_of=classes_of, classes=classes, levels=levels)


def _short(tools: list[str], prefix: str, limit: int = 5) -> str:
    names = [t[len(prefix) :] for t in tools]
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def summary(conn: Connector) -> list[str]:
    """What this connector's tools do, before the owner picks."""
    lines = [conn.display]
    if conn.reads:
        lines.append(f"  reads: {_short(conn.reads, conn.prefix)}")
    if conn.changes:
        lines.append(f"  changes others can see: {_short(conn.changes, conn.prefix)}")
    if conn.always_asks:
        lines.append(f"  always asks, at every level: {_short(conn.always_asks, conn.prefix)}")
    for cls, tools in conn.own_class.items():
        lines.append(
            f"  not changed by any level, in the class '{cls}' "
            f"(make trust-promote CLASS={cls}): {_short(tools, conn.prefix)}"
        )
    if conn.skipped:
        lines.append(
            f"  not changed by any level (named like a change but classified as a read): "
            f"{_short(conn.skipped, conn.prefix)}"
        )
    lines.append(f"  anything else from {conn.display}: unclassified here, keeps asking")
    return lines


def _tool_list(label: str, tools: list[str], prefix: str) -> list[str]:
    """`label` then every tool name (short form), wrapped under it."""
    names = ", ".join(t[len(prefix) :] for t in tools)
    return textwrap.wrap(
        f"{label} {names}", width=92, initial_indent="      ", subsequent_indent="        "
    )


def details(conn: Connector) -> list[str]:
    """Tool by tool, what each level lets this connector do: the `?` answer."""
    p = conn.prefix
    lines = [f"  What each level means for {conn.display}:"]
    for level in ("strict", "balanced", "relaxed"):
        reads, changes = PRESETS[level]
        lines.append(f"    {level}")
        groups: dict[str, list[str]] = {}
        for tools, lvl in ((conn.reads, reads), (conn.changes, changes)):
            groups.setdefault(lvl, []).extend(tools)
        for lvl in (policy.AUTO, policy.NOTIFY, policy.REVIEW):
            if groups.get(lvl):
                label = {
                    policy.AUTO: "run without asking:",
                    policy.NOTIFY: "run, then tell you:",
                    policy.REVIEW: "ask first:",
                }[lvl]
                lines += _tool_list(label, groups[lvl], p)
        if not (conn.reads or conn.changes):
            lines.append("      no tools that a level changes")
    lines.append("    at every level")
    if conn.always_asks:
        lines += _tool_list("always ask (deletes, share links, money):", conn.always_asks, p)
    for cls, tools in conn.own_class.items():
        lines += _tool_list(
            f"keep their own setting, class '{cls}' (make trust-promote CLASS={cls}):", tools, p
        )
    if conn.skipped:
        lines += _tool_list("keep asking (named like a change, filed as a read):", conn.skipped, p)
    lines += textwrap.wrap(
        "a send to someone not on your known-recipients list asks; and once a turn has "
        "read untrusted content (an email, a shared file), any change after it asks "
        "first and says why.",
        width=92,
        initial_indent="      ",
        subsequent_indent="      ",
    )
    return lines


def effect(conn: Connector, level: str) -> str:
    reads, changes = PRESETS[level]
    parts = []
    if conn.reads:
        parts.append(f"reads {PLAIN_LEVEL[reads]}")
    if conn.changes:
        parts.append(f"changes others can see {PLAIN_LEVEL[changes]}")
    return f"{conn.display} — {level}: " + ("; ".join(parts) or "no tools to change") + "."


def current_levels(config_dir: Path) -> dict[str, str]:
    return dict(load_config("policy", config_dir).get(LEVELS_TABLE, {}) or {})


def run(
    *,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    is_tty: bool = False,
    ask: Callable[[str], str] = input,
    validate: Callable[[Path], bool] = default_validate,
    out: Callable[[str], None] = print,
) -> int:
    config_dir = Path(config_dir)
    try:
        if not is_tty:
            raise Refused("this asks a question per connector; run it at a terminal.")
        cfg = Configs.load(config_dir)
        conns = connectors(cfg)
        current = current_levels(config_dir)
        out(
            "For each connector, pick how much it may do without asking. Enter keeps the "
            "current level (strict if never set). Only connectors you have enabled at "
            "claude.ai/settings/connectors matter; skip the rest."
        )
        choices: dict[str, str] = {}
        for conn in conns:
            out("")
            for line in summary(conn):
                out(line)
            now = current.get(conn.display, "strict")
            while True:
                answer = ask(
                    f"  trust level? [s]trict (ask for everything) / [b]alanced / [r]elaxed"
                    f" / ? for details  (Enter = keep {now}): "
                )
                key = answer.strip().lower()[:1]
                if key not in _HELP:
                    break
                for line in details(conn):
                    out(line)
            if key in _KEYS and (_KEYS[key] != now or conn.display in current):
                choices[conn.display] = _KEYS[key]
            elif key and key not in _KEYS:
                out(f"  '{answer.strip()}' is not s, b or r — keeping {now}.")
        change = change_for(choices, conns)
        if not change.levels:
            out("\nNothing to change.")
            return 0
        out("")
        for conn in conns:
            if conn.display in choices:
                out(effect(conn, choices[conn.display]))
        out(
            "Always asks, at every level: deletes, share links, money, new recipients, "
            "granting access."
        )
        if not confirm("Write these levels? [y/N] ", yes=False, is_tty=is_tty, ask=ask):
            out("Not changed.")
            return 1
        out(write_change(config_dir, change, validate))
    except Refused as e:
        out(f"trust-levels: refused — {e}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    del argv
    return run(is_tty=sys.stdin.isatty())


if __name__ == "__main__":
    raise SystemExit(main())
