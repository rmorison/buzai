"""U1: the per-turn provenance writer — the UserPromptSubmit hook entry point.

Claude Code fires UserPromptSubmit once per turn, before that turn's tool calls.
For this single-principal instance every prompt arrives over the owner's
authenticated Remote Control attach, so the turn is marked `owner` (KTD3). The
kind is overridable via $BUZAI_TURN_KIND, so a future automation/inbound injector
can reuse the same writer with its own provenance (e.g. BUZAI_TURN_KIND=automation).

A turn that another Claude session started (a SendMessage from a peer session, or a
subagent's hand-back) is not the owner speaking. Claude Code delivers it as a prompt that
opens "Another Claude session sent a message:" with an `<agent-message from=…>` wrapper.
That turn is marked kind `peer`, which resolves to untrusted-external, and its leg state
starts with untrusted_content: whatever the peer relayed, including content third
parties wrote, counts toward the trifecta like an inbound email would (#65). Claude
Code's own `crossSessionInbound` setting decides whether such a message is delivered at
all; `make trust-install` sets it to `hold` unless the owner chose a value.

A write failure exits non-zero but never deletes an existing file: absence and a
stale file both resolve fail-closed downstream (provenance → untrusted-external),
so the gate is never weakened by a writer hiccup.

Register in .claude/settings.json (see trust/settings.example.json):
    {"hooks": {"UserPromptSubmit": [{"hooks": [
        {"type": "command", "command": "\\"$CLAUDE_PROJECT_DIR\\"/trust/bin/mark-turn"}]}]}}
"""

from __future__ import annotations

import json
import os
import sys

from . import legstate
from .model import Leg
from .provenance import read_provenance, write_provenance

DEFAULT_KIND = "owner"
PEER_KIND = "peer"
PEER_PREFIX = "Another Claude session sent a message:"
STATE_DIR = ".buzai/legstate"


def read_payload(stream=None) -> dict:
    """The UserPromptSubmit hook's JSON on stdin, or {} when there is none."""
    stream = stream or sys.stdin
    try:
        if stream.isatty():
            return {}
        data = json.loads(stream.read() or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_peer_turn(payload: dict) -> bool:
    """A turn another Claude session started. Matches the delivery wrapper, or an
    explicit origin field should the hook payload carry one."""
    origin = payload.get("turnOrigin") or payload.get("origin")
    if isinstance(origin, str) and origin.lower() == "peer":
        return True
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return False
    head = prompt.lstrip()[:400]
    return head.startswith(PEER_PREFIX) or head.startswith("<agent-message ")


def main(argv=None, stream=None, state_dir=STATE_DIR) -> int:
    payload = read_payload(stream)
    peer = is_peer_turn(payload)
    kind = PEER_KIND if peer else (os.environ.get("BUZAI_TURN_KIND") or DEFAULT_KIND)
    # Stamp a per-turn counter so the gate can scope trifecta leg-state to the turn
    # (legs reset each UserPromptSubmit). Read the prior turn's id and increment;
    # a missing or non-int prior id starts the count at 1.
    prior = read_provenance().get("turn_id")
    turn_id = prior + 1 if isinstance(prior, int) else 1
    try:
        write_provenance({"kind": kind, "turn_id": turn_id})
    except OSError as exc:  # leave any existing file in place; fail-closed downstream
        print(f"buzai mark-turn: could not write provenance: {exc!r}", file=sys.stderr)
        return 1
    session = payload.get("session_id")
    if peer and isinstance(session, str) and session:
        try:  # the same scope the gate uses: session:turn
            legstate.accumulate(f"{session}:{turn_id}", {Leg.UNTRUSTED_CONTENT}, state_dir)
        except OSError as exc:  # the peer tier still holds; only the seeded leg is lost
            print(f"buzai mark-turn: could not seed leg state: {exc!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
