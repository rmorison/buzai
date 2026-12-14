# Getting started — your first session

Setup ended with **LIVE**. This is what to do next: a short first session, in the order
you'll meet things. Each step gives a prompt to type and what you should see. It takes
about ten minutes.

Commands marked *on the server* run in the `buzai` account (`sudo -u buzai -i`), from
`~/buzai-assistant`.

---

## 1. Attach

Open **[claude.ai/code](https://claude.ai/code)** in a browser, or the **Claude app →
Code tab** on desktop or phone. Sign in with the **same** Claude account you used during
setup.

**You should see:** a session named **`buzai-assistant`** in the session list. Open it.
That is your assistant, running on your machine; the browser and the app are just windows
onto it, and you can switch between them freely.

Nothing there? See [`TROUBLESHOOTING.md`](TROUBLESHOOTING.md) — the first section covers
exactly this.

## 2. Your first approval prompt

Every action the assistant takes passes through the trust gate, and reading your private
data **asks first** by default. So the first real request brings up an approval prompt.

**You should see**, before anything is read, a prompt like:

> Hook PreToolUse:… requires confirmation … policy:review for '…' — approval required

with buttons such as **Deny** / **Allow once** (in a terminal: **Yes** / **No**).

**Answer "Allow once"** (or **"Yes"**). Never pick an option like **"Yes, and don't ask
again"** or **"Always allow"**: it writes a Claude Code allow-rule that **bypasses the
trust gate** for that tool from then on. [`TRY-IT.md`](TRY-IT.md) explains why. If a
routine read asks too often, step 6 shows the safe way to quiet it.

## 3. A first useful read

**Type:** *"What's on my calendar today?"*

**You should see:** an approval prompt (step 2). Allow it once, and you get today's events.
You may be asked more than once in a turn — once per calendar tool the assistant calls
(listing your calendars, then their events).

**Then type:** *"And this week?"*

**You should see:** another prompt, then your week. Each new request asks again; that is
the gate doing its job, not a fault.

(No calendar connected? Ask about whatever you did connect — *"What tasks are due
today?"* for Todoist, or *"What are my most recent emails about?"* for Gmail. Same prompt,
same answer.)

## 4. Teach it something

The assistant keeps what you tell it in **hubs**: plain markdown notes, one per area of
your life (home, finances, a project), in a **private git repository on your server,
outside the buzai checkout**. Every fact it records is one commit you can review later.

**Once, on the server, if you haven't already:**

```bash
make hub-init     # creates the hub store (~/hubs by default); safe to re-run
```

A private remote for backups is optional for now —
[`SETUP.md` §9](SETUP.md#9-hubs--your-private-versioned-knowledge-base) covers it.
Without one, facts are kept on the server only.

**Type:** *"Remember that my car's registration renews every March."*

**You should see:** an approval prompt for a command that runs `scripts/hub_commit.py`
(it is a shell command, so it asks). Allow it once. The assistant then confirms what it
recorded and in which hub (for example, a new `home` or `vehicles` hub).

## 5. Review what it recorded

**Type:** *"What changed?"*

**You should see:** an approval prompt for `scripts/hub_review.py` (allow it once), then a
count and a **numbered, plain-language list**, newest first: what was recorded, why, and
how long ago. No diffs.

**Then answer by number**, e.g. *"Approve 1."*

**You should see:** a confirmation that item 1 is settled. Ask *"What changed?"* again and
it is gone from the list.

To turn something down, say *"Reject 2."* **You should see:** the assistant asks for your
reason, then whether to **remove** the fact or **replace** it with a value you give. It
never makes up a correction. Anything you don't answer stays pending and comes up next
time — that is intended.

## 6. Fewer prompts for routine reads

Once you trust a read, you can let it run without asking. Today you do this in a small
personal config file; [`TUNING.md`](TUNING.md) is the reference and describes any easier
way as it becomes available.

**On the server**, create or edit `trust/config/policy.local.toml` (it is gitignored, so
your choices stay yours):

```toml
[classes_of]
"mcp__claude_ai_Google_Calendar__list_events"    = "calendar_read"
"mcp__claude_ai_Google_Calendar__list_calendars" = "calendar_read"
"mcp__claude_ai_Google_Calendar__get_event"      = "calendar_read"
"mcp__claude_ai_Google_Calendar__search_events"  = "calendar_read"
"mcp__claude_ai_Google_Calendar__suggest_time"   = "calendar_read"

[classes]
calendar_read = "auto"     # or "notify": runs, then tells you what it did
```

Then check it:

```bash
make trust-check
```

**You should see:** `trust-check` lines ending in `gate self-test passed`. No restart is
needed — the gate rereads its config on the next action.

**Type:** *"What's on my calendar tomorrow?"*

**You should see:** your events, with no approval prompt. Creating, changing, deleting or
responding to events still asks, as does anything sent to someone else: only the read-only
tools listed above changed. Reads still count toward the gate's risky-combination check,
so the loud warning in [`TRY-IT.md`](TRY-IT.md) §3 still fires. To undo, delete the lines
or set `calendar_read = "review"`.

## 7. Where next

- **[`TRY-IT.md`](TRY-IT.md)** — make each safety feature fire on purpose, and read the
  audit log.
- **[`TUNING.md`](TUNING.md)** — relax or tighten the gate: other connectors, trusted
  recipients, actions that must always ask.
- **[`TROUBLESHOOTING.md`](TROUBLESHOOTING.md)** — reconnecting, re-auth, restarts.
- **[`SMOKE-TEST.md`](SMOKE-TEST.md)** — the full check that your instance is stood up
  and working (`make smoke`).
