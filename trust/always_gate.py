"""U6: the always-gate list — force approval regardless of tier or leg count.

An action class on the always-gate list always requires approval. Sends are
additionally gated when the recipient is not in the known-recipients list
(known-recipients.toml), which is itself a protected config (R8/R10) so a tool
call cannot pre-seed it to dodge the gate.
"""

from __future__ import annotations


def known_recipients(config: dict) -> set[str]:
    return set(config.get("recipients", []) or [])


def values_at(value, parts):
    """Values at a recipient path below `value`: `a.b` steps into tables, `a[]` into
    every item of a list. A list or string at the end of the path yields its strings."""
    if not parts:
        if isinstance(value, str):
            yield value
        elif isinstance(value, (list, tuple)):
            for v in value:
                if isinstance(v, (str, int, float)):
                    yield str(v)
        return
    head, rest = parts[0], parts[1:]
    each = head.endswith("[]")
    key = head[:-2] if each else head
    if not isinstance(value, dict):
        return
    child = value.get(key)
    if each:
        if isinstance(child, (list, tuple)):
            for item in child:
                yield from values_at(item, rest)
    else:
        yield from values_at(child, rest)


def _extract_recipients(tool_input: dict, fields) -> list[str]:
    """Recipients named in `tool_input` at any of `fields`. A field is a key (`to`) or a
    path into nested input (`attendees[].email`, `recipients[].email_address`)."""
    out = []
    for field in fields:
        out.extend(values_at(tool_input, [p for p in str(field).split(".") if p]))
    return out


# connector-legs `recipients` marker on a rule: how the tool names who it reaches.
#   "fields"    — in recipient_fields; a call that names nobody asks (it can't be checked)
#   "free_text" — inside free text (an SMTP command line, @mentions in a comment): asks
#   "none"      — nowhere in the input (reminders to existing signers, a public upload
#                 link): asks
UNCHECKABLE = {"free_text", "none"}


def is_always_gated(
    action_class_name,
    tool_name,
    tool_input,
    ag_config,
    kr_config,
    has_external_send=False,
    recipient_modes=(),
    always_ask=False,
    extra_fields=(),
):
    """Return (gated: bool, reason: str|None).

    The new-recipient check fires when the action class is recipient-gated, the tool
    carries a `recipients` marker, or the call carries the external-send leg — so a send
    tool with no classes_of mapping still can't reach a new recipient without approval.

    `always_ask` and `extra_fields` come from the tool's connector-legs rules
    (`always_ask = true`, a rule's own `recipient_fields`), so an owner can gate their
    own server's tools in the same local file that classifies them.
    """
    listed = set(ag_config.get("classes", []) or [])
    if action_class_name in listed:
        return True, f"always-gate: action class '{action_class_name}' requires approval"
    if always_ask:
        return True, f"always-gate: '{tool_name}' is marked always_ask and requires approval"

    modes = set(recipient_modes or ())
    uncheckable = modes & UNCHECKABLE
    if uncheckable:
        where = "in free text" if "free_text" in uncheckable else "not in the request"
        return True, (
            f"always-gate: '{tool_name}' reaches people the gate can't check "
            f"(recipients {where}) and requires approval"
        )

    send_classes = set(ag_config.get("recipient_gated_classes", []) or [])
    recipient_send = action_class_name in send_classes or "fields" in modes
    if recipient_send or has_external_send:
        fields = list(ag_config.get("recipient_fields", ["to", "recipient", "recipients"]))
        fields += [f for f in extra_fields if f not in fields]
        known = known_recipients(kr_config)
        recipients = _extract_recipients(tool_input or {}, fields)
        for recip in recipients:
            if recip not in known:
                return True, f"always-gate: send to new recipient '{recip}' requires approval"
        # A recipient send that names no recipient still goes to someone the gate can't
        # see: a saved draft sent by id, or a reply to the original sender. It can't be
        # checked against the known list, so it asks.
        if not recipients and recipient_send:
            return True, (
                f"always-gate: '{action_class_name}' with no visible recipient "
                "(a saved draft or a reply) requires approval"
            )
    return False, None
