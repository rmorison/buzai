"""What could stop asking? Read the audit log and propose `make trust-promote` commands.

Behind `/trust-review` (and `make trust-review`). Read-only: it opens the audit log and
the trust config for reading and prints. It never writes a policy file and never runs the
command it proposes. The owner runs that, in their own terminal.

What the log can and cannot say. The gate writes one entry per decision it makes, before
the tool runs. When it decides `ask`, the owner's answer happens in Claude Code
afterwards and is not recorded anywhere this script can read. So a count here is "the gate
asked N times", never "you approved N times", and the output says so. A tool the owner
always declined looks the same as one they always approved; only they know which.

Only asks caused by the standing policy (`policy:review`) count. Asks from the always-gate
list, the trifecta warning or an unclassified tool are not promotion candidates. Every
proposal is also run through trust-promote's own checks before it is printed, so the
summarizer cannot suggest an always-gate class, or anything else the writer would refuse,
even from a log or config it did not expect. Bash is never proposed: the gate cannot tell
one shell command from another.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.trust_promote import (  # noqa: E402
    PLAIN_LEVEL,
    Configs,
    Refused,
    looks_like_a_change,
    plan,
    server_name,
    short_name,
)
from trust import policy  # noqa: E402
from trust.config_loader import DEFAULT_CONFIG_DIR  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
LOG = REPO_ROOT / "audit" / "audit.jsonl"
NEVER_PROPOSED = {"Bash"}


@dataclass
class Asked:
    tool: str
    count: int = 0
    first: str = ""


@dataclass
class Proposal:
    cls: str
    level: str
    tools: list[str] = field(default_factory=list)  # TOOLS= (empty: CLASS alone)
    asked: list[Asked] = field(default_factory=list)

    @property
    def count(self) -> int:
        return sum(a.count for a in self.asked)

    @property
    def since(self) -> str:
        return min(a.first for a in self.asked)[:10]

    def command(self) -> str:
        cmd = f"make trust-promote CLASS={self.cls} LEVEL={self.level}"
        return cmd + (f" TOOLS={','.join(self.tools)}" if self.tools else "")


def asked_by_policy(lines: Iterable[str]) -> dict[str, Asked]:
    """Per tool: how often the standing policy made the gate ask, and since when. Pure.
    Skips unparseable lines, like `make audit`."""
    out: dict[str, Asked] = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        e = e.get("entry", e)
        if e.get("decision") != "ask" or not str(e.get("reason", "")).startswith("policy:review"):
            continue
        tool = e.get("tool")
        if not isinstance(tool, str) or not tool:
            continue
        ts = str(e.get("ts", ""))
        a = out.setdefault(tool, Asked(tool, first=ts))
        a.count += 1
        if ts and (not a.first or ts < a.first):
            a.first = ts
    return out


def _slug(tool: str) -> str:
    return server_name(tool).lower().replace(" ", "_").replace("-", "_")


def propose(
    asked: dict[str, Asked], cfg: Configs, min_count: int = 3
) -> tuple[list[Proposal], list[str]]:
    """(proposals, notes on what was left out and why). Pure w.r.t. its inputs."""
    groups: dict[str, Proposal] = {}
    notes: list[str] = []
    for a in sorted(asked.values(), key=lambda a: (-a.count, a.tool)):
        if a.count < min_count:
            continue
        tool, times = a.tool, f"asked {a.count} times"
        if tool in NEVER_PROPOSED:
            notes.append(
                f"{tool} — {times}. Not suggested: the gate cannot tell one shell command "
                "from another, so promoting it would let every command run (docs/TUNING.md)."
            )
            continue
        if not cfg.is_mapped(tool):
            notes.append(f"{tool} — {times}. Unclassified, so it keeps asking until it is.")
            continue
        if cfg.class_of(tool) in cfg.always_gate:
            continue  # never a candidate, and not worth a line
        if cfg.level_of_tool(tool) != policy.REVIEW:
            continue  # promoted since
        send = cfg.is_send(tool)
        if not send and looks_like_a_change(tool):
            notes.append(
                f"{tool} — {times}. Classified as a read but named like a change; it should "
                "be classified with external_send before anything else (docs/TUNING.md)."
            )
            continue
        cls = cfg.class_of(tool)
        if cls != tool:
            key, tools = cls, []
        elif tool.startswith("mcp__"):
            key, tools = f"{_slug(tool)}_{'send' if send else 'read'}", [tool]
        else:
            key, tools = tool, []
        p = groups.setdefault(key, Proposal(key, policy.AUTO))
        p.tools.extend(tools)
        p.asked.append(a)
        if send:
            p.level = policy.NOTIFY
    proposals = []
    for p in groups.values():
        try:
            plan(p.cls, p.level, p.tools, cfg)
        except Refused as e:
            notes.append(f"{p.cls} — not suggested: {e}")
            continue
        proposals.append(p)
    proposals.sort(key=lambda p: -p.count)
    return proposals, notes


def describe(p: Proposal) -> str:
    by_server: dict[str, list[str]] = {}
    for a in p.asked:
        by_server.setdefault(server_name(a.tool), []).append(short_name(a.tool))
    what = "; ".join(f"{s}: {', '.join(names)}" for s, names in by_server.items())
    kind = "changes others can see" if p.level == policy.NOTIFY else "reads"
    return (
        f"{what} ({kind}) — the gate asked {p.count} times since {p.since}. "
        f"After the change it {PLAIN_LEVEL[p.level]}."
    )


def checkout_display(root: Path = REPO_ROOT) -> str:
    home = Path.home()
    try:
        return "~/" + str(root.relative_to(home))
    except ValueError:
        return str(root)


def render(proposals: list[Proposal], notes: list[str], min_count: int) -> str:
    out = [
        "The audit log records that the gate asked, not what you answered: these are counts "
        "of asks, not approvals. Promote only what you remember approving every time.",
        "Each command shows everything it would change, and asks you, before it writes.",
        "",
    ]
    if not proposals:
        out.append(f"Nothing was asked often enough to suggest (at least {min_count} times).")
    for i, p in enumerate(proposals, 1):
        out.append(f"{i}. {describe(p)}")
        out.append("   To stop asking, run this yourself, in your own terminal:")
        out.append(f"       cd {checkout_display()}")
        out.append(f"       {p.command()}")
        out.append("")
    if notes:
        out.append("Not suggested:")
        out.extend(f"  - {n}" for n in notes)
    out.append("")
    out.append(
        "Deletes, share links, money, new recipients and granting access always ask; "
        "they are never suggested."
    )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--log", type=Path, default=LOG)
    p.add_argument("--min", type=int, default=3, dest="min_count")
    p.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    a = p.parse_args(argv)
    if not a.log.exists() or a.log.stat().st_size == 0:
        print("No gate decisions logged yet, so there is nothing to suggest.")
        return 0
    try:
        cfg = Configs.load(a.config_dir)
    except Refused as e:
        print(f"trust-review: {e}")
        return 1
    with a.log.open() as fh:
        asked = asked_by_policy(fh)
    proposals, notes = propose(asked, cfg, a.min_count)
    print(render(proposals, notes, a.min_count))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
