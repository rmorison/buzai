# Tuning the gate — relax and tighten as you build trust

The trust gate ships **strict**: almost everything asks for approval. That's deliberate —
you should start by seeing what the assistant wants to do, then relax the gate for the
actions you trust, at your own pace.

**The assistant proposes; you run.** The assistant can suggest a change, but it never
makes one: loosening the gate is always a command you run yourself, in your own
terminal, from the checkout. Three commands cover almost all of it.

## Pick a level per connector — `make trust-levels`

```bash
cd ~/buzai-assistant
make trust-levels
```

For each connector with a preset (Gmail, Google Calendar, Google Drive, Google Docs, Sheets
and Slides, Slack, Todoist, Dropbox, Xero, Claude Docs), plus any local server you've
classified with `make trust-classify`, it lists what the tools do and asks for a level:

- **strict** — everything asks. The shipped default.
- **balanced** — reads run without asking. Changes others can see (creating events,
  adding tasks, writing files) still ask.
- **relaxed** — reads run without asking. Changes others can see run and tell you
  afterwards. A send to someone not on your known-recipients list still asks. The gate
  reads recipients from the fields listed in `always-gate.toml` (`to`, `cc`, `bcc`,
  `channel`, event attendees, share targets, signers, and so on). A tool that names its
  recipients only in free text, or not at all, always asks.

Gmail's `send_message`, `reply` and `forward` are left out of every level: they belong to
the `send_email` class, which also asks for a send whose recipients the call doesn't name
(sending a saved draft, a plain reply). To let mail to known recipients go without
asking, promote that class on its own: `make trust-promote CLASS=send_email LEVEL=notify`.

Press Enter to keep a connector's current level; skip the ones you haven't connected.
It shows the level you chose last time, and you can re-run it whenever you like. `make
setup` offers it once, as an optional step after the connectors pause; skipping leaves
everything strict.

At every level, the always-gate list still asks: deletes, share links, money, new
recipients, granting access. A tool the presets don't classify keeps asking too.

## Bash: what runs, what asks

Every Bash command asks, except on your own turns when it only reads: `git show`, `git
log`, `grep`, `sed -n 1,40p`, `head` and similar, joined by `;`, `&&` or `|`. A command
that just prints one file is sent back to the assistant with "use the Read tool". Two
settings in `trust/config/policy.local.toml` turn these off:

```toml
[bash]
read_only = "review"      # ask about read-only commands too
redirect_reads = false    # ask instead of pointing the assistant at Read
```

Details and limits: [`trust/README.md`](../trust/README.md), "Built-in tools & the Bash
blind spot".

## Ask what could stop asking — `/trust-review`

In a session, type **`/trust-review`**. The assistant reads the audit log and lists what
the gate keeps asking about, for example:

```
1. Google Calendar: list_events (reads) — the gate asked 14 times since 2026-12-08.
   After the change it will run without asking.
   To stop asking, run this yourself, in your own terminal:
       cd ~/buzai-assistant
       make trust-promote CLASS=google_calendar_read LEVEL=auto TOOLS=mcp__claude_ai_Google_Calendar__list_events
```

The counts are times the gate **asked**. The log doesn't record what you answered, so
promote only what you remember approving every time. The assistant prints the command and
stops there; it never runs it and never edits the trust config. Bash and the always-gate
list are never suggested. `make trust-review` prints the same list in a terminal.

## Change one thing — `make trust-promote` / `make trust-demote`

```bash
make trust-promote CLASS=google_calendar_read LEVEL=auto TOOLS=mcp__claude_ai_Google_Calendar__list_events
make trust-demote  CLASS=google_calendar_read            # back to review (asks)
```

- `CLASS` — the action class to change. `TOOLS=a,b,c` (optional) puts those tools in it
  first.
- `LEVEL` — `auto` (runs without asking), `notify` (runs, then tells you), or `review`
  (asks).
- `YES=1` skips the confirmation. Without a terminal and without `YES=1`, it refuses.

`trust-promote` says what will change in plain words ("Google Calendar reads
(get_event, list_events) will run without asking.") and asks before it writes. It
refuses, whatever the command line says:

- a class on the always-gate list, or a tool bound to one;
- a level other than `auto`, `notify` or `review`;
- a tool with no classification in `connector-legs.toml` (the gate keeps asking for those
  anyway);
- a tool classified as a read whose name says it changes something (a `send_…` tool caught by
  a connector's read wildcard): fix its classification first.

`trust-demote` only tightens (to `review` by default, or `notify`), and needs no
confirmation.

Both write `trust/config/policy.local.toml`, keeping what's already there and your
comments. They keep a dated backup beside it (`policy.bak-<time>.local.toml`, gitignored),
run the `make trust-check` validation, and put the backup back if that fails.

## A sane tuning path

1. **Start strict** (the shipped defaults). Run the [`TRY-IT.md`](TRY-IT.md) experiments and
   a day or two of real use; watch what asks.
2. **Pick a level per connector** with `make trust-levels` once you know which ones you
   use.
3. **Run `/trust-review`** now and then, and run the commands it prints for the things
   you always approve — one class at a time.
4. **Add trusted recipients** as they come up.
5. **Leave the always-gate list alone** unless you have a specific irreversible action to
   add. The whole point is that some things should always pause for a human.
6. **Check the audit log** (`make audit`) after changes to confirm the gate is doing what
   you expect — see [`TRY-IT.md`](TRY-IT.md) §6.

Promotions are reversible: `make trust-demote`, or `make trust-levels` back to strict.

## Reference: the configuration files

Everything above writes plain configuration in `trust/config/`; you can also edit it by
hand. For the deeper reference see `trust/README.md`.

> **Keep your tuning personal and gitignored.** Every config file has a `*.local.toml`
> companion (e.g. `policy.local.toml`) that is **gitignored** and overrides the shipped
> defaults. Put *your* promotions and recipients there, not in the tracked files — so your
> personal trust choices never get shared or overwritten by an update.
>
> A local file adds to the shipped one; it can't weaken it:
> - **Rules** in `connector-legs.local.toml` are added to the shipped rules. Use them to
>   classify your own MCP servers. A local rule can add legs to a shipped tool, but it
>   never removes one: a tool gets the legs of the best shipped match *and* the best local
>   match.
> - **Always-gate lists** (`classes`, `recipient_gated_classes`, `recipient_fields`) only
>   grow.
> - **A shipped gate binding holds.** A shipped tool bound to an always-gate class (a
>   delete, a share link) or to a recipient-checked send class (`send_email`) stays there,
>   whatever `policy.local.toml` maps it to.
> - **Your known-recipients list** replaces the shipped one, which is empty.
>
> The assistant can't change these files for you: an edit from a session that has read
> untrusted content is denied, and any other edit always asks. Make the change yourself.

### The standing policy — auto / notify / review

`trust/config/policy.toml` decides, per kind of action, whether it runs silently, runs and
tells you, or asks first:

- **`review`** — ask before acting. The default for anything not listed.
- **`notify`** — act, then report what it did with an undo affordance.
- **`auto`** — act silently, logged to the audit trail.

As you gain confidence in a recurring action, promote it — with `make trust-promote`, or
by hand in `policy.local.toml`:

```toml
[classes]
# you've watched it append to your metrics sheet 20 times and it's always right:
sheet_append = "notify"
# routine, low-stakes, you never want to be asked:
create_task  = "auto"
```

A class matches exact names. `[classes_of]` puts tools into a class (`"<tool>" = "<class>"`);
a tool without an entry is its own class. `make trust-levels` records your choices in a
`[connector_levels]` table; the gate ignores that table, it's there so the next run can
show what you picked.

Read-only inspection of your own workspace already ships as `auto` (it doesn't prompt for
reads), which matches Claude Code's normal behavior — but those reads still count toward
the trifecta, so a later risky combination is still caught.

### Classifying your connectors

The gate only reasons correctly about a connector if it knows what that connector's tools
**touch**. `trust/config/connector-legs.toml` maps each tool to its trifecta "legs"
(`private_read`, `untrusted_content`, `external_send`). It ships:

- **Active** presets for the common managed connectors (Gmail, Calendar, Drive, Docs,
  Sheets, Slides, Slack, Todoist, Dropbox, Xero, Claude Docs), with their real tool names. Each carries a `read_tools` list: the tools
  known to change nothing. The gate ignores it; `make trust-levels` uses it to name the
  reads it promotes, and a tool not on it keeps asking.
- **Commented** presets for ~13 directory connectors (Slack, Notion, GitHub, …). To enable
  one: add the connector, run `/mcp` to read its **real** tool names, then uncomment its
  block and fix the `match` patterns to those names.

**The classification rubric** (be conservative — a mislabel is a security hole):

- A read of external or shared content (mail, issues, shared docs, invites) →
  `private_read` + `ingests_untrusted`.
- Any action others can see (post, comment, create, assign, share) → `external_send`.
- Destructive or irreversible actions (delete, money, share-links) → **hard-gate** them
  (see below).

If you connect something the catalog doesn't cover, the gate still protects you — an
unclassified tool simply **asks** every time. Classifying it just gives it the right
behavior (and lets you promote it).

**Your own MCP servers** (`claude mcp add`) are classified with:

```bash
make trust-classify                 # every local server, one at a time
make trust-classify SERVER=email    # just one
make trust-classify SERVER=email TOOLS_FILE=tools.txt   # an HTTP server, or one that won't start
```

It starts each stdio server, asks it for its tools, and goes through them one by one. For
each tool it suggests a category, from the server's own read-only and destructive
annotations and from the tool's name, and you confirm or change it:
- a read;
- a change others can see;
- a send, and how it names its recipients: in a field (which one), in free text, or not
  at all;
- always ask.

It writes one block per server to `connector-legs.local.toml`. Re-running it replaces that
server's block. Then `make trust-levels` offers the server like any claude.ai connector. It
runs only in your terminal: the assistant can suggest it, but never runs it.

### Always-gate — actions that must always ask

`trust/config/always-gate.toml` is a short list of high-blast-radius action classes that
**always** require approval, regardless of tier or any policy promotion: money movement,
new-recipient sends, destructive deletes, share-links, granting new access. These can't be
promoted away — that's the point. Add your own irreversible operations here.

### Deny — calls that must never run

`trust/config/deny.toml` refuses a call outright, at every tier, before any other check.
Nothing can promote a deny away, and a local file can only add denies. A deny names a tool,
and optionally an argument and the values that trigger it. That lets you keep a tool's
safe form and refuse its dangerous one, such as a raw mail-protocol tool whose SMTP form
would put recipients beyond every recipient check. Put your own denies in
`deny.local.toml`; the shipped file's comments have a worked example.

### Messages from other Claude sessions

Your other Claude sessions can message this one, and a subagent's final report comes back
the same way. Neither is you speaking, and either can relay content someone else wrote.
So a turn another session started is marked untrusted. It starts with the
untrusted-content leg already counted, and a send from it meets the risky-combination
check, just as it would after reading an inbound email.

Whether such a message is delivered at all is Claude Code's `crossSessionInbound`
setting. `make trust-install` sets it to `hold` in `.claude/settings.json` unless you
already chose a value. `hold` parks each message for your approval in the app; `accept`
delivers it; `refuse` turns peer messages off.

### Known recipients — stop gating sends to people you trust

A send to a **new** recipient always asks (so injected content can't quietly reach a new
address). Once you've confirmed a recipient is safe, add them to
`trust/config/known-recipients.local.toml` and sends to them stop tripping the
new-recipient gate:

```toml
recipients = ["teammate@example.com", "myself@example.com"]
```

Some sends can't be checked against the list, so they always ask:
- a recipient-checked send that names nobody, such as a Gmail draft sent by id, or a reply
  that goes to the original sender;
- a tool marked `recipients = "free_text"` in `connector-legs.toml`: its recipients are in
  free text, like an SMTP command line or `@` mentions in a comment;
- a tool marked `recipients = "none"`: nobody is named in the request, like a reminder to a
  request's existing signers, or a public upload link.

When you classify your own MCP server, mark each send. Use `recipients = "fields"` when it
names recipients in a field. If that field is nested, add its path to `recipient_fields` in
`always-gate.local.toml`, for example `"recipients[].email_address"`. Otherwise use one of
the other two.

The known-recipients file is itself protected — the assistant can't pre-seed it to dodge
the gate.
