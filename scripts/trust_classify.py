"""Classify a local MCP server's tools for the trust gate: `make trust-classify`.

The claude.ai connectors ship with rules in connector-legs.toml. A server you add
yourself (`claude mcp add`) has none, so every call asks and the gate can't tell its
reads from its sends. This walks you through it, one tool at a time:

  1. It lists the server's live tools. For a stdio server it starts the server itself,
     with the command and environment Claude Code would use, and asks it for its tool
     list (MCP `tools/list`). For an HTTP server, or when starting it fails, pass a tool
     list instead: TOOLS_FILE=path, holding a `tools/list` JSON result or one tool
     name per line (paste from `/mcp`).
  2. It asks whether the server brings in content other people wrote (mail, chat,
     shared documents, web pages): that raises the untrusted-content leg on its reads.
  3. For each tool it suggests a category, from the server's own annotations
     (`readOnlyHint`, `destructiveHint`) and from the tool's name, and you confirm or
     change it: a read, a change others can see, a send (and how it names recipients),
     or always ask.
  4. It writes one block per server into trust/config/connector-legs.local.toml, between
     marker comments, replacing that server's earlier block. A backup is kept, `make
     trust-check` runs on the result, and a failure puts the old file back.

Local rules can only add to the shipped ones (trust/config_loader.py), so nothing
written here can loosen a claude.ai connector. Then `make trust-levels` offers the
server like any other connector.

This runs in the owner's terminal and refuses without one. The assistant can suggest it
but never runs it: classifying a server decides what runs without asking.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.trust_check import normalize_server  # noqa: E402
from scripts.trust_promote import Refused, default_validate, looks_like_a_change  # noqa: E402
from trust.config_loader import DEFAULT_CONFIG_DIR  # noqa: E402

LOCAL_LEGS = "connector-legs.local.toml"
_SERVER = re.compile(r"^[A-Za-z0-9_-]+$")
_FIELD = re.compile(r"^[A-Za-z0-9_]+(\[\])?(\.[A-Za-z0-9_]+(\[\])?)*$")

# key -> (label in the prompt, what it means in the summary)
CHOICES = {
    "r": ("read", "reads"),
    "c": ("change others can see", "changes others can see"),
    "s": ("send to named recipients", "sends to named recipients"),
    "t": ("send, recipients in free text", "sends with recipients in free text (always ask)"),
    "n": ("send naming nobody", "sends naming nobody (always ask)"),
    "a": ("always ask", "always ask (deletes, share links, permission grants)"),
}
PROMPT = "[r]ead / [c]hange others see / [s]end to named recipients / [t] free-text recipients / [n] send naming nobody / [a]lways ask"


@dataclass
class Tool:
    name: str  # short name, without the mcp__<server>__ prefix
    description: str = ""
    read_only: bool | None = None
    destructive: bool | None = None


@dataclass
class Decision:
    tool: str
    kind: str  # a CHOICES key
    fields: tuple[str, ...] = ()


# --- finding the server ---------------------------------------------------------------


def server_configs(cwd: Path, home: Path) -> dict[str, dict]:
    """MCP server entries Claude Code would load here: user scope, then the project's
    .mcp.json, then local (per-project) scope, later ones winning."""
    out: dict[str, dict] = {}

    def load(path: Path) -> dict:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    user = load(home / ".claude.json")
    out.update(user.get("mcpServers", {}) or {})
    out.update(load(cwd / ".mcp.json").get("mcpServers", {}) or {})
    project = (user.get("projects", {}) or {}).get(str(cwd), {}) or {}
    out.update(project.get("mcpServers", {}) or {})
    return {k: v for k, v in out.items() if isinstance(v, dict)}


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand(value: str, env: dict[str, str]) -> str:
    """`${VAR}` and `${VAR:-default}`, as Claude Code expands them in MCP config."""
    return _VAR.sub(lambda m: env.get(m.group(1), m.group(2) or ""), value)


def _tool_from(obj) -> Tool | None:
    if isinstance(obj, str):
        return Tool(obj.strip()) if obj.strip() else None
    if not isinstance(obj, dict) or not obj.get("name"):
        return None
    ann = obj.get("annotations") or {}
    desc = (obj.get("description") or "").strip().splitlines()
    return Tool(
        name=str(obj["name"]),
        description=desc[0] if desc else "",
        read_only=ann.get("readOnlyHint"),
        destructive=ann.get("destructiveHint"),
    )


def tools_from_text(text: str, prefix: str) -> list[Tool]:
    """A `tools/list` result (or its `tools` array), or one name per line."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        data = data.get("result", data).get("tools", [])
    items = data if isinstance(data, list) else text.splitlines()
    tools = []
    for item in items:
        tool = _tool_from(item)
        if tool is None:
            continue
        if tool.name.startswith(prefix):
            tool.name = tool.name[len(prefix) :]
        tools.append(tool)
    return tools


def list_tools_stdio(entry: dict, timeout: float = 60.0) -> list[Tool]:
    """Start a stdio server and ask it for its tools. Raises Refused on any failure."""
    if entry.get("type", "stdio") != "stdio" or not entry.get("command"):
        raise Refused(
            "this server isn't a local stdio server, so its tools can't be listed from "
            "here. Pass TOOLS_FILE=path with its tool names (paste from /mcp)."
        )
    env = dict(os.environ)
    env.update({k: expand(str(v), env) for k, v in (entry.get("env") or {}).items()})
    argv = [expand(str(entry["command"]), env)] + [
        expand(str(a), env) for a in entry.get("args") or []
    ]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
        )
    except OSError as e:
        raise Refused(f"couldn't start the server ({e}). Pass TOOLS_FILE=path instead.") from e
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def reply(want_id: int) -> dict:
        while time.monotonic() < deadline:
            if not sel.select(max(0.0, deadline - time.monotonic())):
                break
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == want_id:
                if "error" in msg:
                    raise Refused(f"the server answered with an error: {msg['error']}")
                return msg.get("result") or {}
        raise Refused("the server didn't answer in time. Pass TOOLS_FILE=path instead.")

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "buzai-trust-classify", "version": "1"},
                },
            }
        )
        reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools: list[Tool] = []
        cursor, n = None, 2
        while True:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": n,
                    "method": "tools/list",
                    "params": {"cursor": cursor} if cursor else {},
                }
            )
            result = reply(n)
            tools += [t for t in map(_tool_from, result.get("tools", []) or []) if t]
            cursor, n = result.get("nextCursor"), n + 1
            if not cursor:
                return tools
    except (OSError, BrokenPipeError) as e:
        raise Refused(f"the server stopped ({e}). Pass TOOLS_FILE=path instead.") from e
    finally:
        sel.close()
        proc.kill()
        proc.wait()


# --- deciding -------------------------------------------------------------------------


def suggest(tool: Tool, prefix: str) -> str:
    """The suggested CHOICES key: the server's own annotations first, then the name."""
    if tool.destructive:
        return "a"
    if tool.read_only:
        return "r"
    if looks_like_a_change(prefix + tool.name):
        return "c"
    return "r"


def _q(s: str) -> str:
    return json.dumps(s)


def render_block(server: str, prefix: str, untrusted: bool, decisions: list[Decision]) -> str:
    reads = sorted(d.tool for d in decisions if d.kind == "r")
    lines = [
        f"# >>> trust-classify: {server}",
        f"# Written by make trust-classify on {datetime.now(timezone.utc):%Y-%m-%d}. Re-run",
        "# it to change these; edits inside the markers are replaced.",
        "[[rule]]",
        f"match = {_q(prefix + '*')}",
        'legs = ["private_read"]',
    ]
    if untrusted:
        lines.append("ingests_untrusted = true")
    lines.append("read_tools = [" + ", ".join(_q(t) for t in reads) + "]")
    for d in sorted(decisions, key=lambda d: d.tool):
        if d.kind == "r":
            continue
        lines += ["", "[[rule]]", f"match = {_q(prefix + d.tool)}"]
        if d.kind == "a":
            lines += ['legs = ["private_read"]', "always_ask = true"]
            continue
        lines.append('legs = ["external_send"]')
        if d.kind == "s":
            lines.append('recipients = "fields"')
            if d.fields:
                lines.append("recipient_fields = [" + ", ".join(_q(f) for f in d.fields) + "]")
        elif d.kind == "t":
            lines.append('recipients = "free_text"')
        elif d.kind == "n":
            lines.append('recipients = "none"')
    lines.append(f"# <<< trust-classify: {server}")
    return "\n".join(lines) + "\n"


def replace_block(text: str, server: str, block: str) -> str:
    pat = re.compile(
        rf"^# >>> trust-classify: {re.escape(server)}\n.*?^# <<< trust-classify: "
        rf"{re.escape(server)}\n",
        re.S | re.M,
    )
    if pat.search(text):
        return pat.sub(lambda _m: block, text, count=1)
    sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block


def write_block(
    config_dir: Path,
    server: str,
    block: str,
    validate: Callable[[Path], bool] = default_validate,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> str:
    path = config_dir / LOCAL_LEGS
    old = path.read_text() if path.exists() else ""
    new = replace_block(old, server, block)
    if new == old:
        return "already written — nothing to change."
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:
        raise Refused(
            f"{LOCAL_LEGS} would not be valid TOML ({e}). Nothing was changed; check the "
            "file by hand."
        ) from e
    backup = None
    if path.exists():
        backup = config_dir / f"connector-legs.bak-{now():%Y%m%dT%H%M%S}.local.toml"
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(new)
    os.replace(tmp, path)
    if not validate(config_dir):
        if backup is not None:
            shutil.copy2(backup, path)
        else:
            path.unlink()
        raise Refused("make trust-check failed on the result (output above). It was put back.")
    kept = f" Previous version kept as {backup.name}." if backup else ""
    return f"wrote {LOCAL_LEGS} and make trust-check passed.{kept}"


# --- the conversation -----------------------------------------------------------------


def classify_server(
    server: str,
    tools: list[Tool],
    prefix: str,
    ask: Callable[[str], str],
    out: Callable[[str], None],
) -> tuple[bool, list[Decision]]:
    answer = ask(
        f"\nDoes {server} bring in content other people wrote (mail, chat, shared "
        "documents, web pages)? [Y/n] "
    )
    untrusted = not answer.strip().lower().startswith("n")
    out(f"\n{server} has {len(tools)} tools. For each: {PROMPT}")
    decisions = []
    for tool in tools:
        hint = suggest(tool, prefix)
        note = []
        if tool.read_only:
            note.append("server says read-only")
        if tool.destructive:
            note.append("server says destructive")
        out(f"\n  {tool.name}" + (f" — {tool.description}" if tool.description else ""))
        if note:
            out(f"    ({'; '.join(note)})")
        while True:
            key = ask(f"    Enter = {CHOICES[hint][0]}: ").strip().lower()[:1] or hint
            if key in CHOICES:
                break
            out(f"    '{key}' isn't one of r, c, s, t, n, a.")
        fields: tuple[str, ...] = ()
        if key == "s":
            raw = ask(
                "    Which input field holds the recipients? A key or a path such as "
                "recipients[].email_address, comma-separated (Enter = to/cc/bcc/"
                "recipients and the other usual fields): "
            )
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            bad = [p for p in parts if not _FIELD.match(p)]
            if bad:
                out(f"    Not a field path: {', '.join(bad)} — using the usual fields only.")
                parts = []
            fields = tuple(parts)
        decisions.append(Decision(tool.name, key, fields))
    return untrusted, decisions


def run(
    *,
    server: str = "",
    tools_file: str = "",
    config_dir: Path = DEFAULT_CONFIG_DIR,
    cwd: Path | None = None,
    home: Path | None = None,
    is_tty: bool = False,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    lister: Callable[[dict], list[Tool]] = list_tools_stdio,
    validate: Callable[[Path], bool] = default_validate,
) -> int:
    config_dir = Path(config_dir)
    cwd = cwd or Path.cwd()
    home = home or Path.home()
    try:
        if not is_tty:
            raise Refused("this asks a question per tool; run it at a terminal.")
        configs = server_configs(cwd, home)
        if server:
            names = [server]
        else:
            names = sorted(configs)
            if not names:
                raise Refused(
                    "no local MCP servers are configured here (claude mcp list). "
                    "claude.ai connectors already have rules; make trust-levels covers them."
                )
            out("Local MCP servers: " + ", ".join(names))
        if tools_file and len(names) != 1:
            raise Refused("TOOLS_FILE lists one server's tools; name it with SERVER=….")
        wrote = []
        for name in names:
            if not _SERVER.match(name):
                out(f"\n{name}: skipped — a server name with characters this can't classify.")
                continue
            prefix = normalize_server(name)
            try:
                if tools_file:
                    tools = tools_from_text(Path(tools_file).read_text(), prefix)
                elif name in configs:
                    out(f"\nAsking {name} for its tools…")
                    tools = lister(configs[name])
                else:
                    raise Refused(f"'{name}' isn't configured here. Pass TOOLS_FILE=path.")
            except (Refused, OSError) as e:
                out(f"\n{name}: skipped — {e}")
                continue
            if not tools:
                out(f"\n{name}: skipped — it lists no tools.")
                continue
            untrusted, decisions = classify_server(name, tools, prefix, ask, out)
            out(f"\n{name}:")
            for key, (_label, summary) in CHOICES.items():
                picked = [d.tool for d in decisions if d.kind == key]
                if picked:
                    out(f"  {summary}: {', '.join(picked)}")
            if ask(f"Write these rules for {name}? [y/N] ").strip().lower() != "y":
                out("Not written.")
                continue
            block = render_block(name, prefix, untrusted, decisions)
            out(write_block(config_dir, name, block, validate))
            wrote.append(name)
        if wrote:
            out(
                "\nNext: make trust-levels picks how much "
                + ", ".join(wrote)
                + " may do without asking. Until then every call still asks."
            )
    except Refused as e:
        out(f"trust-classify: refused — {e}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default="")
    ap.add_argument("--tools-file", default="")
    args = ap.parse_args(argv)
    return run(server=args.server, tools_file=args.tools_file, is_tty=sys.stdin.isatty())


if __name__ == "__main__":
    raise SystemExit(main())
