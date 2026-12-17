#!/usr/bin/env python3
"""Template: a credential-broker MCP server. Copy it, then replace the example tool.

A broker holds a credential the assistant must not read. It runs as its own Unix user,
which alone can read the credential, and the assistant reaches it only through the
tools defined here, over an ssh forced command (docs/CREDENTIAL-BROKER.md). The gate
can classify each tool by name (`make trust-classify`), where a script run through Bash
would show up only as "Bash".

Rules for the tools you write:

- **Expose operations, not the credential.** No tool returns the token, runs a command
  or takes a URL. Each one does one thing the assistant needs.
- **Check every argument against an allowlist** you control here (approved folders,
  fixed document IDs, known recipients) and refuse anything else. The gate checks
  recipients on its side; this is the server's own backstop.
- **Annotate honestly.** `readOnlyHint` and `destructiveHint` seed `trust-classify`'s
  suggestions. A tool that changes anything is not read-only.
- **Log every call.** One JSON line per call to BROKER_AUDIT_LOG, readable by the broker
  user only.

Stdlib only, so it runs under the system python3 with nothing to install.

Environment (set in the broker user's forced command, not by the assistant):
  BROKER_DATA_DIR    the example tool's directory (default ~/data)
  BROKER_ALLOW       comma-separated names the example tool may read
  BROKER_AUDIT_LOG   where each call is logged (default ~/broker-audit.jsonl)
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

PROTOCOL = "2025-06-18"
SERVER = {"name": "credential-broker", "version": "1"}

TOOLS: dict[str, dict] = {}


class Refusal(Exception):
    """An argument outside the allowlist. Returned to the assistant as a tool error."""


def tool(name: str, description: str, schema: dict, *, read_only: bool, destructive: bool):
    """Register a tool. `schema` is the JSON Schema of its arguments."""

    def wrap(fn: Callable[..., str]) -> Callable[..., str]:
        TOOLS[name] = {
            "fn": fn,
            "spec": {
                "name": name,
                "description": description,
                "inputSchema": schema,
                "annotations": {"readOnlyHint": read_only, "destructiveHint": destructive},
            },
        }
        return fn

    return wrap


# --- your tools ------------------------------------------------------------------------
# Replace this example with the operations your credential is for. It reads one of a
# fixed set of files from the broker's data directory, which stands in for "call the API
# with the token, for a resource on the allowlist".


def _allowed() -> set[str]:
    return {n.strip() for n in os.environ.get("BROKER_ALLOW", "").split(",") if n.strip()}


@tool(
    "read_allowed",
    "Read one of the broker's allowlisted documents by name.",
    {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "An allowlisted name."}},
        "required": ["name"],
    },
    read_only=True,
    destructive=False,
)
def read_allowed(name: str) -> str:
    if name not in _allowed() or "/" in name or name.startswith("."):
        raise Refusal(f"'{name}' is not on this broker's allowlist")
    data = Path(os.environ.get("BROKER_DATA_DIR", Path.home() / "data"))
    return (data / name).read_text()


# An API call follows the same shape. The token file is readable only by the broker user:
#
# @tool("list_invoices", "Invoices in a date range (read-only).", {...},
#       read_only=True, destructive=False)
# def list_invoices(start: str, end: str) -> str:
#     token = (Path.home() / ".secrets" / "api-token").read_text().strip()
#     req = urllib.request.Request(f"{BASE}/invoices?from={start}&to={end}",
#                                  headers={"Authorization": f"Bearer {token}"})
#     with urllib.request.urlopen(req, timeout=30) as resp:
#         return resp.read().decode()


# --- the protocol ----------------------------------------------------------------------


def _audit(entry: dict) -> None:
    path = Path(os.environ.get("BROKER_AUDIT_LOG", Path.home() / "broker-audit.jsonl"))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps({"at": datetime.now(UTC).isoformat(), **entry}) + "\n")
    except OSError:
        pass  # logging must not take the tool down


def _call(params: dict) -> dict:
    name = params.get("name", "")
    args = params.get("arguments") or {}
    entry = TOOLS.get(name)
    if entry is None:
        return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
    try:
        text = entry["fn"](**args)
        _audit({"tool": name, "args": args, "ok": True})
        return {"content": [{"type": "text", "text": text}]}
    except (Refusal, TypeError, OSError) as e:
        _audit({"tool": name, "args": args, "ok": False, "error": str(e)})
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:  # noqa: BLE001 - one bad input must not end the session
        error = f"internal error ({type(e).__name__})"
        _audit({"tool": name, "args": args, "ok": False, "error": error})
        return {"content": [{"type": "text", "text": error}], "isError": True}


def handle(msg: dict) -> dict | None:
    """One JSON-RPC message in, its response out (None for a notification)."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}}, "serverInfo": SERVER}
    elif method == "tools/list":
        result = {"tools": [t["spec"] for t in TOOLS.values()]}
    elif method == "tools/call":
        result = _call(msg.get("params") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main() -> int:
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
