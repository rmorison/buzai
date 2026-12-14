# Quickstart

Zero to an attached, trust-gated, always-on assistant in about 30 minutes.
Steps only — every pause links its reference section in [`SETUP.md`](SETUP.md).

**You need:** a Linux machine you control that stays on and online — usually one you
are already logged into, such as a desktop at home — a Claude.ai subscription
(Pro/Max/Team/Enterprise), and a browser on any machine. (Separate server instead? See
[Installing on a remote host](HOST-BOOTSTRAP.md#installing-on-a-remote-host).)

**Two accounts are involved.** Your **admin account** (any sudo-capable user) is
used once — step 1 runs four root actions: create the `buzai` user, enable
linger, wire the login environment, set a default git identity. The **`buzai` account** — unprivileged, no sudo,
password locked — is where everything else runs, during setup and forever after.
You reach it from your admin account with `sudo -u buzai -i` from step 2 on.

## 1. Bootstrap the host (as your admin account)

```bash
# on the host, as your normal sudo-capable account — the ONLY root step
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo bash
```

Creates the dedicated `buzai` user, enables linger, wires the systemd user bus,
and verifies it all. It copies no ssh keys unless you ask — only wanted on a remote
host ([Installing on a remote host](HOST-BOOTSTRAP.md#installing-on-a-remote-host)). Idempotent — and if you forget
`sudo`, it refuses loudly instead of installing into your own account.
([HOST-BOOTSTRAP.md](HOST-BOOTSTRAP.md))

## 2. Switch into `buzai` and run setup

```bash
# still on the host, from your admin account
sudo -u buzai -i
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | bash
```

(Remote host with your keys copied? `ssh buzai@<host>` gets you there too.)

That fetches the repo to `~/buzai-assistant` and runs **`make setup`**, which probes each
step, skips what's done, and **pauses only at the three manual steps**.

The one-liner runs in a shell of its own, so when setup pauses, yours is still in your
home directory. Every `make` command below runs from the checkout, so change into it
first:

```bash
cd ~/buzai-assistant
```

Then, at each pause, do the step and re-run `make setup` (it resumes where you left
off):

1. **Sign in** — `make setup` stops and tells you to run `make auth`. Trust the folder
   (it's your own checkout), pick **"1. Claude account with subscription"**, open the
   printed URL in your browser, paste the code back, then leave with `/exit`.
   ([SETUP.md §3](SETUP.md))
2. **Connectors**: sign in to the services you want the assistant to use (Gmail,
   Calendar, Drive, Slack and so on) at
   [claude.ai/settings/connectors](https://claude.ai/settings/connectors), then press
   Enter. The common ones ship with trust-gate rules. Type `skip` to go on without them:
   the assistant then can't read or act on your mail, calendar or files until you add
   some. ([SETUP.md §4](SETUP.md))
   A little later setup offers a **trust level per connector** — press Enter to skip
   (everything asks first) or **y** to choose. At each connector, `?` lists what each
   level lets it do, tool by tool. `make trust-levels` changes it any time.
   ([TUNING.md](TUNING.md))
3. **Remote Control consent** — `make prime-consent`: answer **y** (the only
   prompt), confirm the session shows at [claude.ai/code](https://claude.ai/code),
   stop it with **Ctrl-C**; it prints the next step (`make setup`). ([SETUP.md §6](SETUP.md))

Setup finishes by starting the service and running the live check — it ends with
**LIVE** (`make liveness`), which does not depend on anyone being attached.

## 3. First use: attach

Open **[claude.ai/code](https://claude.ai/code)** or the **Claude mobile app → Code
tab**, signed into the **same** account — your `buzai-assistant` session appears
automatically. ([SETUP.md §7](SETUP.md))

Then follow **[`GETTING-STARTED.md`](GETTING-STARTED.md)** — a ten-minute first session:
answering the first approval prompt, reading your calendar, teaching it a fact, and
reviewing what it recorded.

## 4. Verify it's really working

```bash
# in the buzai account (sudo -u buzai -i), from ~/buzai-assistant
make smoke      # preflight gate for the smoke test (SC1–SC9)
```

Ask the assistant one small thing (e.g. *"list my calendars"*), then `make audit` —
the action shows as `tier=OWNER`: that's the trust gate on every call. Full
verification: [SMOKE-TEST.md](SMOKE-TEST.md). See what the gate protects and try to
trip it on purpose: [SECURITY-MODEL.md](SECURITY-MODEL.md) + [TRY-IT.md](TRY-IT.md).

## Coming back later

Every future admin session is just `sudo -u buzai -i` and `cd ~/buzai-assistant` — `make
help` is the verb index (`make service-status`, `make audit`, `make liveness`, …). Your
sudo account is only the way in; nothing you run as `buzai` needs root, and root
itself is only needed again for OS-level work on the host.

---

Anything unclear or broken here is a bug — please file it.
