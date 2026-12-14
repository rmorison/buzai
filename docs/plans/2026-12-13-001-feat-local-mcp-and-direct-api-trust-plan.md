---
title: Trust for local MCP servers and direct API access - Plan
type: feat
date: 2026-12-13
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
origin: https://github.com/rmorison/buzai/issues/60
---

# Trust for local MCP servers and direct API access - Plan

## Goal Capsule

- **Objective:** an owner can connect their own MCP servers and API credentials to buzai, and the trust gate classifies, recipient-checks and limits them as precisely as it does the claude.ai connectors. A raw credential is never one Bash command away from the assistant.
- **Means:** six changes, one issue each, landed in order (below).
- **Authority:** each issue, then this plan. Where they disagree, the issue wins.
- **Stop conditions:** stop and comment on the issue if a change would loosen any shipped classification, make a shipped deny or always-gate class removable, or let the assistant change trust config without an owner-run command.
- **Execution profile:** one pull request per issue, in order. #60 first; the others depend on it.

---

## Product Contract

### Problem Frame

A real always-on assistant, before buzai, collected this kind of setup:
- **Local MCP servers:** a self-hosted mail server, a Sheets server on a service account, an owner-written chat bot, a read-only archive reached over ssh as another Unix user, and a duplicate of a claude.ai connector.
- **Direct API credentials used from scripts:** cloud-drive keys and OAuth tokens, an accounting connection, a git token, a mail password, sync tool tokens, and search and analytics keys.

What an inventory of it showed:

- **No safe place for local rules.** Local config files merge by key and a list replaces a list, so one local `[[rule]]` silently replaces every shipped rule (#60).
- **Recipients the gate can't see.** Send tools name recipients in nested lists of objects, in free text (a raw SMTP command, `@` mentions in a comment), or nowhere (signature reminders, public upload links) (#61).
- **Calls that should never run.** A raw protocol tool aimed at SMTP bypasses every recipient check, yet its read-only form is useful. The gate can only ask (#62).
- **No help classifying.** Every local server's tools must be hand-written into TOML, and `trust-levels` never offers them (#63).
- **Credentials in reach of Bash.** Every direct credential was readable by the assistant's account, and an allowed `python3 -c` (or passwordless sudo) made any of them usable for send, delete or share with no prompt. Narrow MCP wrappers don't help while the raw key is readable (#64).
- **Untrusted content from other sessions.** Messages from other Claude sessions, including artifacts third parties wrote, drove actions with no untrusted-content leg (#65).

### Requirements

- **R1 (#60). Local rules add to shipped rules; they never replace them.**
  - Local connector rules are appended to the shipped ones and ranked by the same most-specific-match rule, with a local rule winning a tie.
  - The always-gate lists only grow.
  - `trust-check` refuses a local rule that would loosen a shipped send or always-gated tool.
- **R2 (#61). Every way a send names its recipients is covered.**
  - Recipient fields accept nested paths (`a[].b`).
  - A tool can be marked as having free-text recipients or none; such a tool always asks.
- **R3 (#62). Deny rules can match on a call's arguments.**
  - A deny rule matches a tool plus an argument value. It refuses the call at every tier, before anything else.
  - Shipped denies can't be removed by local config or promotion.
- **R4 (#63). `make trust-classify` classifies local servers.**
  - It runs in the owner's terminal and classifies each connected local server's live tools. MCP annotations and tool names are hints only; the owner confirms each tool.
  - It writes the result to local config, and `trust-levels` then covers those servers.
- **R5 (#64). Direct credentials sit behind a broker account.**
  - Each direct credential lives with a separate Unix user. The assistant reaches it only through a narrow MCP server that runs as that user.
  - Setup refuses sudo for the service account and flags any credential file the account can read.
  - Unattended jobs with no agent in the loop stay outside the gate, on their own narrow credentials.
- **R6 (#65). Messages from other sessions count as untrusted.**
  - A message from another Claude session counts as untrusted content.
  - Accepting such messages is an explicit setup choice, off by default.

### Non-goals

- **Classifying Bash commands by pattern.** With a general-purpose interpreter allowed, no pattern list is sound. Bash stays a declared blind spot, and credentials are kept out of its reach structurally (R5).
- **Vetting third-party MCP servers.** The owner chooses their servers. buzai classifies what each server exposes, not how well it's written.
- **Server-side policies.** A mail server's own recipient allowlist is a good backstop and the docs recommend one. The gate does not depend on it.

---

## Key Technical Decisions

- **KTD1. Merge each list field by its meaning, not by one generic rule.**
  - Rule lists are appended.
  - Gate class lists are unioned.
  - The known-recipients list stays owner-replaceable, as already documented.

  A generic "lists append" would let a local file add an always-gate class but never let the owner trim their own known recipients. A generic "lists replace" is today's footgun.
- **KTD2. Loosening is refused when the merged config is checked, not when a file is written.** The gate reads local files directly, so a hand edit never goes through `trust-promote`. `trust-check`, and the gate's own config load, compare the merged config with the shipped one and refuse a local rule that drops `external_send` from, or shadows, a shipped send or always-gated tool.
- **KTD3. A recipient the gate can't see means the call asks.** Free text, missing recipients and unparseable paths all count as "not on the known list".
- **KTD4. Denies run first and are append-only.** Step 0 of the gate, ahead of the protected-config and always-gate steps, so no later step can turn a deny into an ask.
- **KTD5. The broker is a separate Unix user plus an ssh forced command.** This uses only stock OpenSSH and systemd, needs no daemon of buzai's own, and has already proven itself in a real deployment (a read-only archive server reached exactly this way). The template server exposes a fixed tool list, with arguments checked against allowlists such as approved folders or fixed document IDs.
- **KTD6. Hints suggest, the owner decides.** MCP annotations (`readOnlyHint`, `destructiveHint`) and verb-shaped names pre-fill `trust-classify`'s suggestions. Nothing is written without the owner confirming it.

---

## Implementation Units

1. **#60: merge local config additively.** Change `trust/config_loader.py` (merge by field), add the loosening check to `scripts/trust_check.py`, and add tests. Unblocks #63.
2. **#61: recipient paths and markers.** Change `trust/always_gate.py` (nested paths, free-text and none markers) and read the marker from connector-legs. Add tests.
3. **#62: deny table.** Add a new protected `deny.toml`, a step-0 check in `trust/gate.py`, an audit field and tests.
4. **#63: `make trust-classify`.** Add a new script that reuses `trust_promote`'s guard, writing and backup code, and teach `trust_levels` about classified local servers. Add tests.
5. **#64: credential broker.** Write the docs (SETUP and TUNING), add a template MCP server under `deploy/`, and add the preflight checks (no sudo, no readable credential files). Add tests.
6. **#65: cross-session messages count as untrusted.** Provenance for a turn driven by a peer-session message, plus a setup prompt. Add tests.

## Verification

- Each unit: `make test` and CI green, plus gate tests showing the new protection holds against an owner-tier promotion.
- After #60, #61 and #63: classify a scratch local server end to end with `trust-classify`, promote its reads with `trust-levels`, and show its send still asks for a new recipient.
- After #64: on a smoke-test install, the service account has no sudo and preflight flags a planted readable key.
