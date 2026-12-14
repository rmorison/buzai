# Host bootstrap — provision a dedicated user account

**Step 0, before [`docs/QUICKSTART.md`](QUICKSTART.md) / [`SETUP.md`](SETUP.md).**
This provisions a dedicated, unprivileged Linux user to host one buzai instance.
It's OS-level (runs as root) and the same on any Debian/Ubuntu/RHEL-family host.

The usual host is a machine you are already logged into and that stays on — a desktop
at home, say. You install there and switch into the service account with
`sudo -u buzai -i`. Putting buzai on a separate machine instead is optional; see
[Installing on a remote host](#installing-on-a-remote-host).

## The one-liner

From any sudo-capable account on the host:

```bash
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo bash
```

(Prefer to read first? `install.sh` is short, plain bash, and lives at the repo root.
From a clone, `make bootstrap` runs the same thing. Override the account name with
`BUZAI_USER=<name>`.)

The root phase is **idempotent** — re-running it changes nothing already in place.
It is also the **only time root is used**: everything after it, setup and normal
operation alike, runs inside the unprivileged `buzai` account. It:

1. **Creates the `buzai` account** (`useradd -m -s /bin/bash`; no sudo, no extra
   groups, password left **locked** on purpose — you switch in with `sudo -u`, never a
   password).
2. **Enables linger** (`loginctl enable-linger`) — lets the account's `systemctl --user`
   services start at boot and keep running after logout; what makes "always-on" real.
3. **Wires `XDG_RUNTIME_DIR` into the account's login init file** — so `sudo -u buzai -i`,
   the way you switch in, can reach the per-user systemd bus (*"Failed to connect to bus"*,
   the classic trip-up; an ssh login sets it through `pam_systemd`, a sudo switch does not).
   The target is the **first existing** of `.bash_profile` / `.bash_login` /
   `.profile` — bash login shells read only the first one, and Debian skel ships
   `.profile` while RHEL-family skel ships `.bash_profile` — never `.bashrc`: the
   stock `.bashrc` returns early in non-interactive shells, so a line there
   silently never runs for scripted logins.
4. **Sets a default git identity for the account** (`~/.gitconfig`, `name = buzai`,
   `email = buzai@localhost`) — your hub store is a git repository and `make hub-init`
   refuses to commit without a committer identity, which a fresh account does not have.
   Skipped if one is already set, and safe to change any time: it is only a fallback,
   because every hub write stamps the assistant's own author on the commit.
5. **Verifies both failure modes separately**: (a) the per-user systemd *manager* runs
   (linger problem if not), and (b) a fresh *login* is correctly wired (login-file
   problem if not). It fails loudly naming which one broke.

It copies **no ssh keys** by default, so `ssh buzai@host` is refused until keys are
added. That is only wanted on a remote host — see
[Installing on a remote host](#installing-on-a-remote-host).

## Why a dedicated account

One buzai instance = one Linux user = one principal. A dedicated account **isolates**
the assistant's workspace, hubs, secrets, and Claude credentials from your personal
account — the trust gate's blast radius stops at this user — and gives a clean home for
`~/.claude/.credentials.json`, `~/.config/buzai/secrets/`, and `~/buzai-assistant`.

## Next: switch into `buzai` and run the user phase

From your sudo-capable account on the host:

```bash
sudo -u buzai -i
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | bash
```

The user phase fetches the repo into `~/buzai-assistant` and hands off to
`make setup` (see [`SETUP.md`](SETUP.md)). It refuses to run inside a
sudo-capable account (the forgot-`sudo`-in-step-1 footgun) — override with
`BUZAI_ALLOW_ADMIN_INSTALL=1` only if you truly mean to.

## Installing on a remote host

Optional. Most installs don't need this section.

You might put buzai on a separate host — a small server elsewhere — for more durable
access, or because the machine you usually use is a laptop that is often asleep or
offline. You'll then want to ssh straight into the service account rather than ssh
in as yourself and `sudo -u` across.

**A caveat first.** Many websites block traffic from data-center address ranges. A
copy hosted in a data center (a cloud VPS) can find that its web access fails on
sites that work fine from a home connection. If the assistant's browsing matters to
you, a machine at home is the safer choice.

To copy your ssh keys into the account, set the opt-in after `sudo`:

```bash
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo BUZAI_COPY_SSH_KEYS=1 bash
```

(From a clone: `make bootstrap BUZAI_COPY_SSH_KEYS=1`.) The bootstrap then copies
your admin account's `authorized_keys` to the `buzai` account and lists each copied
key by fingerprint and comment, so you can see who can now log in. Check that list:
the copy takes every key that can log in as you, old ones included. It is key-only
(the password stays locked) and access-equivalent — anyone holding those keys already
has your sudo. The copy is a **point-in-time snapshot**: revoking a key on your admin
account later does *not* revoke its buzai access — remove it from
`/home/buzai/.ssh/authorized_keys` too. It is skipped when your account has no
`authorized_keys`.

With keys in place you can:

- `ssh buzai@<host>` directly, for setup and every later session;
- `scp` / `rsync` files in and out as `buzai`;
- point an editor's remote-ssh mode (e.g. VS Code Remote-SSH) at `buzai@<host>`.

An ssh login gets `XDG_RUNTIME_DIR` from `pam_systemd` natively, so `systemctl --user`
works there without the login-file line — `sudo -u buzai -i` still works too. A
restrictive `sshd_config` (`AllowUsers` / `AllowGroups`) will still refuse the
account until you add it.

To add keys by hand instead:

```bash
# append rather than install, so an existing authorized_keys is preserved — and
# remember the copy is a snapshot: revoke keys on the buzai account separately
sudo install -d -m 700 -o buzai -g buzai /home/buzai/.ssh
sudo tee -a /home/buzai/.ssh/authorized_keys <~/.ssh/authorized_keys >/dev/null
sudo chown buzai:buzai /home/buzai/.ssh/authorized_keys
sudo chmod 600 /home/buzai/.ssh/authorized_keys
```

## Heads-up: Claude.ai auth is per-account

Managed connectors (Gmail/Calendar/Drive/Todoist) load only under **Claude.ai
subscription auth**, and that auth lives in **this account's own**
`~/.claude/.credentials.json`. A fresh account starts with none — `make setup` pauses
at the login step; inside the buzai account you either `/login` as yourself (the
instance shares your subscription) or copy in a credentials file you established
elsewhere (see `SETUP.md`).

## Manual path (what the script does, by hand)

If you'd rather run the steps yourself (ssh keys for a remote host are under
[Installing on a remote host](#installing-on-a-remote-host)):

```bash
sudo useradd -m -s /bin/bash buzai
sudo loginctl enable-linger buzai
# append to the account's LOGIN init file — bash reads only the first existing of
# .bash_profile / .bash_login / .profile, so on a RHEL-family host (whose skel ships
# .bash_profile and no .profile) target /home/buzai/.bash_profile instead
sudo -u buzai tee -a /home/buzai/.profile >/dev/null <<'EOF'

# wire the per-user systemd bus for `systemctl --user`
export XDG_RUNTIME_DIR=/run/user/$(id -u)
EOF

# git identity — the hub store is a git repo and `make hub-init` will not commit
# without one. Only a fallback: hub writes carry the assistant's own author.
sudo -u buzai tee -a /home/buzai/.gitconfig >/dev/null <<'EOF'

[user]
	name = buzai
	email = buzai@localhost
EOF

# verify (a) — manager up (tests linger, not your login env):
sudo -u buzai XDG_RUNTIME_DIR=/run/user/$(id -u buzai) systemctl --user is-system-running   # → running
# verify (b) — fresh login wired (proves the .profile write landed):
sudo -u buzai -i bash -c 'echo "$XDG_RUNTIME_DIR"; systemctl --user is-system-running'      # → non-empty + running
```

If (a) runs but (b) says *"Failed to connect to bus"*, the login-file write is missing
for this user (or landed in a file the login shell never reads — check which of
`.bash_profile`/`.bash_login`/`.profile` exists) — standing up a *second* account is
the usual place it gets skipped.

## Removing an install

From any sudo-capable account on the host:

```bash
curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo bash -s -- --uninstall
```

From a clone, `make uninstall` runs the same thing under a single `sudo`, so you are
asked for your password once. Override the account name with `BUZAI_USER=<name>`.

It removes the `buzai` account and everything it holds: its home (the checkout in
`~/buzai-assistant`, its Claude credentials, and the hub store if it lives there), its
user service, and linger. In order, it:

1. Checks that the account is one buzai set up: it refuses root, system accounts, the
   account running the uninstall, members of admin groups, and any account without a
   sign of a buzai install (the bootstrap's line in its login file, a checkout, or the
   service unit). A mistyped `BUZAI_USER` therefore can't remove a person's account.
2. Checks the hub store. It finds the store the way the instance does (as the
   account, through its checkout, with the unit's `BUZAI_HUBS_DIR`) and refuses if the
   store holds anything its remote does not: commits not pushed, files not committed,
   or no remote at all. It also refuses if it cannot check. Push first (as `buzai`:
   `make hub-push`), or set `BUZAI_UNINSTALL_DISCARD_HUBS=1` to discard that work. It
   never touches any remote.
3. Asks you to confirm, naming what it will remove: type the account name. It reads
   the answer from your terminal, so it works through `curl | sudo bash`. With no
   terminal it refuses; `BUZAI_UNINSTALL_YES=1` skips the question.
4. Stops everything the account runs: disables linger, stops the service, ends the
   account's login sessions, sends SIGTERM, and after 5 seconds SIGKILL to whatever is
   left (an open `sudo -u buzai -i` shell ignores SIGTERM). It then waits until no
   process of the account remains, and stops with an error, removing nothing, if that
   takes more than 10 seconds.
5. Removes the account with `userdel -r`.
6. Verifies that no account, group, home, linger file or runtime directory is left,
   and names anything that is.

Remote Control environments the instance registered stay listed at
[claude.ai/code](https://claude.ai/code) until you remove them there. So does the hub
store's private remote, if it had one: delete that at its host if you no longer want it.
