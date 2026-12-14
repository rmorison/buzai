#!/usr/bin/env bash
#
# buzai installer — one script, two phases, picked by who runs it.
#
#   ROOT phase (host bootstrap; run with sudo on the machine that will host buzai —
#   usually the always-on machine you are already logged into):
#       curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo bash
#     Creates the dedicated unprivileged user (default: buzai), enables linger,
#     wires XDG_RUNTIME_DIR into its login init file (so `sudo -u buzai -i` reaches
#     the per-user systemd bus), gives the account a default git identity (the hub
#     store needs one), and verifies the per-user systemd manager — the steps
#     documented in docs/HOST-BOOTSTRAP.md. Copies no ssh keys unless asked:
#     BUZAI_COPY_SSH_KEYS=1 copies the invoking admin's authorized_keys so
#     `ssh buzai@host` works, for a remote install. Idempotent: re-running
#     changes nothing that's already in place.
#
#   USER phase (run inside the service account, after `sudo -u buzai -i`):
#       curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | bash
#     Fetches the repo into ~/buzai-assistant (git clone, or tarball when git is absent)
#     and hands off to `make setup`, which drives the rest and pauses only at
#     the inherently manual steps (auth login, connector OAuth, consent prime).
#
#   UNINSTALL (root, from any sudo-capable account; `make uninstall` from a clone):
#       curl -fsSL https://raw.githubusercontent.com/rmorison/buzai/main/install.sh | sudo bash -s -- --uninstall
#     Removes the service account, its home (checkout, credentials, a hub store kept
#     there), its user service and linger, after asking. Refuses while the hub store
#     holds work its remote does not have. Never touches any remote.
#
# Prefer to read before you run? The whole flow is plain `make` verbs — clone the
# repo and run `make bootstrap` (root steps) / `make setup` (user steps) yourself.
#
# Options (env vars):
#   BUZAI_USER=<name>              service account for the root phase   (default: buzai)
#   BUZAI_REPO=<url>               repo to fetch in the user phase      (default: https://github.com/rmorison/buzai)
#   BUZAI_REF=<branch>             branch to fetch in the user phase    (default: main)
#   BUZAI_WORKDIR=<dir>            workspace for the user phase         (default: $HOME/buzai-assistant)
#   BUZAI_COPY_SSH_KEYS=1          root phase: copy the admin's authorized_keys into the
#                                  account, for ssh on a remote install   (default: 0)
#   BUZAI_ALLOW_ADMIN_INSTALL=1    user phase: allow install into a sudo-capable account
#   BUZAI_UNINSTALL_YES=1          uninstall: do not ask for confirmation
#   BUZAI_UNINSTALL_DISCARD_HUBS=1 uninstall: remove even if hub work is not on its remote
#
# Update/upgrade of an existing install is out of scope for now: the user phase
# refuses to overwrite an existing non-empty workspace that isn't a git checkout.
set -euo pipefail

BUZAI_USER="${BUZAI_USER:-buzai}"
BUZAI_REPO="${BUZAI_REPO:-https://github.com/rmorison/buzai}"
# The branch the user phase fetches. Testing a change end to end means installing it
# the way an adopter would, and without this the user phase could only ever fetch the
# default branch — so the one path nobody could rehearse was the published one-liner.
BUZAI_REF="${BUZAI_REF:-main}"
# Not `buzai`: the Remote Control picker labels an environment by its directory's basename,
# so a deployment named after the repo looks the same as a dev checkout of it (#17).
# Whether the caller chose the path is remembered, so an install that predates
# ~/buzai-assistant is only second-guessed when nobody asked for a location.
BUZAI_WORKDIR_GIVEN="${BUZAI_WORKDIR:+given}"   # empty falls back to the default, so is not a choice
BUZAI_WORKDIR="${BUZAI_WORKDIR:-$HOME/buzai-assistant}"

say()  { printf '%s\n' "$*"; }
fail() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

# Root-phase writes into the service home must never follow a planted symlink:
# touch/chmod/chown/append all dereference links, so re-running bootstrap against
# a pre-existing hostile account could redirect a root write to an arbitrary
# target. Refuse loudly — simple and auditable — rather than write around it.
refuse_symlink() {
  if [ -L "$1" ]; then
    fail "$1 is a symlink — refusing: the root phase writes here as root and would follow the link to its target. Remove the link and re-run."
  fi
}

# Guard the #1 footgun: installing the stack into a sudo-capable account defeats
# the isolation the dedicated user exists for. Test capability first (`sudo -n -l`
# catches sudoers.d and google-sudoers grants that a group-name test misses), then
# fall back to admin group names (a password-required sudo grant makes `sudo -n`
# exit nonzero even though the account has rights). Exact-line match, not grep -w:
# '-' is a word boundary, so -w would false-positive on e.g. an 'admin-users' group.
refuse_admin_account() {
  if [ "${BUZAI_ALLOW_ADMIN_INSTALL:-0}" = "1" ]; then
    return 0
  fi
  if sudo -n -l >/dev/null 2>&1 || id -nG | tr ' ' '\n' | grep -qxE 'sudo|wheel|admin|google-sudoers'; then
    fail "account '$(id -un)' is sudo-capable — refusing to install buzai into it.
buzai belongs in its own unprivileged account. You probably meant one of:

    curl -fsSL ${BUZAI_REPO}/raw/${BUZAI_REF}/install.sh | sudo bash    # bootstrap (note: sudo)
    sudo -u ${BUZAI_USER} -i   # then switch in and install there: re-run the one-liner,
                               # or git clone + make setup
                               # (remote host with keys copied: ssh ${BUZAI_USER}@<host>)

Really install into '$(id -un)'? Re-run with BUZAI_ALLOW_ADMIN_INSTALL=1."
  fi
}

# List each key in an authorized_keys file by fingerprint and comment, so the owner sees
# exactly who can now log in. ssh-keygen skips comment and malformed lines on its own;
# when it is missing or can parse nothing, say so rather than print an empty list.
list_ssh_keys() {
  local file="$1" listed=""
  if command -v ssh-keygen >/dev/null 2>&1; then
    listed="$(ssh-keygen -lf "$file" 2>/dev/null || true)"
  fi
  if [ -n "$listed" ]; then
    printf '%s\n' "$listed" | sed 's/^/      /'
  else
    say "      (couldn't list fingerprints — ssh-keygen missing or no key it can parse; inspect $file)"
  fi
}

# Root phase, step 1d. Opt-in (BUZAI_COPY_SSH_KEYS=1), for a remote install: copy the
# invoking admin's authorized_keys so `ssh buzai@host` works (key-only; the password
# stays locked, so this adds no access the admin's sudo didn't already grant). Off by
# default because the usual install is on the machine the owner is sitting at, where
# those keys are the ones allowed INTO it — not its own — and `sudo -u` is the way in.
# Sets the caller's ssh_ready when the account ends up with keys.
copy_admin_ssh_keys() {
  local user="$1" home="$2" admin_home admin_keys key
  if [ "${BUZAI_COPY_SSH_KEYS:-0}" != "1" ]; then
    say "   ssh key copy: off (default; BUZAI_COPY_SSH_KEYS=1 enables it for a remote install)"
  elif [ -z "${SUDO_USER:-}" ] || [ "$SUDO_USER" = "$user" ] || [ "$SUDO_USER" = "root" ]; then
    say "   ssh key copy: no invoking admin to copy from (direct root shell?) — skipped"
  else
    admin_home="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    admin_keys="$admin_home/.ssh/authorized_keys"
    if [ -s "$admin_keys" ]; then
      refuse_symlink "$home/.ssh"
      refuse_symlink "$home/.ssh/authorized_keys"
      install -d -m 700 -o "$user" -g "$user" "$home/.ssh"
      touch "$home/.ssh/authorized_keys"
      # append only keys not already present, so re-runs stay idempotent
      while IFS= read -r key || [ -n "$key" ]; do
        case "$key" in ''|\#*) continue ;; esac
        grep -qxF "$key" "$home/.ssh/authorized_keys" \
          || printf '%s\n' "$key" >>"$home/.ssh/authorized_keys"
      done <"$admin_keys"
      chown "$user:$user" "$home/.ssh/authorized_keys"
      chmod 600 "$home/.ssh/authorized_keys"
      if [ -s "$home/.ssh/authorized_keys" ]; then
        ssh_ready=1
        say "   ssh key copy: copied '$SUDO_USER' authorized_keys — these keys can now log in as $user:"
        list_ssh_keys "$admin_keys"
        say "   (key-only, password stays locked. The copy is a point-in-time snapshot: revoking a key"
        say "    on '$SUDO_USER' later does NOT revoke it here — remove it from $home/.ssh/authorized_keys too.)"
      else
        say "   ssh key copy: no usable keys found in $admin_keys — skipped"
      fi
    else
      say "   ssh key copy: '$SUDO_USER' has no authorized_keys — skipped"
    fi
  fi
}

# The root phase's closing message. The next step is always `sudo -u`: it works on the
# machine the owner is at, which is the usual install. ssh is offered on top only when
# keys were copied, since without them `ssh buzai@host` is refused.
print_next_steps() {
  local user="$1" ssh_ready="$2"
  say ""
  say "Host bootstrap complete. Next, switch into the service account and run the user phase:"
  say ""
  say "    sudo -u $user -i"
  if [ "$BUZAI_REF" = "main" ]; then
    say "    curl -fsSL ${BUZAI_REPO}/raw/${BUZAI_REF}/install.sh | bash"
    # This script cannot know which ref it was fetched from — curl hands it no URL — so a
    # branch bootstrap that did not set BUZAI_REF lands here and the line above installs
    # main onto an account bootstrapped from other code. One line, phrased as an option:
    # the reader who needs it is testing a branch deliberately, and the adopter following
    # QUICKSTART should not be asked whether they did something they did not do.
    say "    (installing a branch? pass BUZAI_REF=<branch> to both phases)"
  else
    say "    curl -fsSL ${BUZAI_REPO}/raw/${BUZAI_REF}/install.sh | BUZAI_REF=${BUZAI_REF} bash"
  fi
  say ""
  # The fallback must fetch the same ref, or it installs main onto an account
  # bootstrapped from a branch.
  local branch_arg=""
  [ "$BUZAI_REF" = "main" ] || branch_arg="--branch ${BUZAI_REF} "
  say "(or: git clone ${branch_arg}${BUZAI_REPO}.git ~/buzai-assistant && cd ~/buzai-assistant && make setup)"
  say ""
  if [ -n "$ssh_ready" ]; then
    say "Optional, for later sessions: from a machine whose key was listed above,"
    say "    ssh $user@<this-host>"
  else
    say "Installing on a remote host and want to ssh straight in as $user? Re-run with"
    say "BUZAI_COPY_SSH_KEYS=1 after sudo (see docs/HOST-BOOTSTRAP.md)."
  fi
}

# ------------------------------------------------------------------ root phase
root_phase() {
  local user="$1" home uid

  say "== buzai host bootstrap (root phase) — service account: $user =="

  # 1a. account — password stays LOCKED by design (you switch in via sudo, never log in)
  if id -u "$user" >/dev/null 2>&1; then
    say "   account '$user' exists — skipping useradd"
  else
    useradd -m -s /bin/bash "$user"
    say "   created account '$user' (password locked)"
  fi
  home="$(getent passwd "$user" | cut -d: -f6)"
  uid="$(id -u "$user")"

  # A pre-existing home not owned by the service user is a hostile-account signal —
  # every write below lands inside it as root, so refuse rather than proceed.
  if [ "$(stat -c %U "$home" 2>/dev/null)" != "$user" ]; then
    fail "home directory $home is not owned by '$user' — refusing to write into it; fix ownership and re-run"
  fi

  # 1b. linger — lets `systemctl --user` services start at boot and survive logout
  if [ "$(loginctl show-user "$user" -p Linger --value 2>/dev/null)" = "yes" ]; then
    say "   linger already enabled"
  else
    loginctl enable-linger "$user"
    say "   linger enabled"
  fi

  # 1c. persist XDG_RUNTIME_DIR — without it `sudo -u buzai -i`, the primary way in, can't
  #     reach the per-user systemd bus ("Failed to connect to bus", the classic trip-up;
  #     an ssh login gets it from pam_systemd, a sudo switch does not). Target the login
  #     init file, NOT ~/.bashrc: the stock skel .bashrc returns early for non-interactive
  #     shells, so a .bashrc line never runs for `su -l -c`/scripted logins. Bash login
  #     shells read only the FIRST existing of .bash_profile/.bash_login/.profile —
  #     Debian skel ships .profile, RHEL-family skel ships .bash_profile and no .profile —
  #     so pick that first existing file (fall back to .profile on a bare home). Quoted
  #     heredoc keeps $(id -u) literal so it evaluates at each login.
  local login_file="$home/.profile" f
  for f in "$home/.bash_profile" "$home/.bash_login" "$home/.profile"; do
    if [ -e "$f" ]; then login_file="$f"; break; fi
  done
  refuse_symlink "$login_file"
  if grep -q 'XDG_RUNTIME_DIR=/run/user' "$login_file" 2>/dev/null; then
    say "   XDG_RUNTIME_DIR already wired in ${login_file##*/}"
  else
    tee -a "$login_file" >/dev/null <<'EOF'

# wire the per-user systemd bus for `systemctl --user`
export XDG_RUNTIME_DIR=/run/user/$(id -u)
EOF
    chown "$user:$user" "$login_file"
    say "   XDG_RUNTIME_DIR wired into ${login_file##*/}"
  fi

  # 1d. ssh access — opt-in, for a remote install (see copy_admin_ssh_keys)
  local ssh_ready=""
  copy_admin_ssh_keys "$user" "$home"

  # 1e. git identity — the hub store is a git repo, and `make hub-init` refuses to commit
  #     without a committer identity. A fresh account has none, so the documented setup
  #     dead-ends at the hub store for every adopter (observed on a clean install: hub-init
  #     failed, personal content stayed in the public checkout, and the preflight kept
  #     blocking service start). Written as a file rather than via `git config`, for the
  #     same reason 1c writes the login file directly: this runs as root before the user
  #     phase installs anything, so git need not exist yet. It is only a fallback —
  #     `hub_commit.py` stamps the assistant's own author on every hub write — so a neutral
  #     account-local identity is the right default, and the owner can change it any time.
  local gitconfig="$home/.gitconfig"
  refuse_symlink "$gitconfig"
  if grep -qs '^[[:space:]]*email[[:space:]]*=' "$gitconfig"; then
    say "   git identity already set in .gitconfig — skipping"
  else
    tee -a "$gitconfig" >/dev/null <<EOF

[user]
	name = $user
	email = $user@localhost
EOF
    chown "$user:$user" "$gitconfig"
    chmod 644 "$gitconfig"
    say "   git identity set ($user <$user@localhost>) — hub-init needs one; change it any time"
  fi

  # verify (a): is the per-user systemd MANAGER running? (tests linger, not login env)
  # The manager can take a moment to come up right after enable-linger.
  local state="" i
  for i in 1 2 3 4 5; do
    state="$(su -s /bin/bash "$user" -c "XDG_RUNTIME_DIR=/run/user/$uid systemctl --user is-system-running 2>/dev/null" || true)"
    case "$state" in running|degraded) break ;; esac
    sleep 1
  done
  case "$state" in
    running)  say "   manager probe: running" ;;
    degraded) say "   manager probe: degraded (a user unit failed — inspect later with systemctl --user status)" ;;
    *) fail "per-user systemd manager not up for '$user' (got: '${state:-none}') — linger or /run/user/$uid problem; see docs/HOST-BOOTSTRAP.md" ;;
  esac

  # verify (b): is a fresh LOGIN correctly wired? (proves 1c persisted AND is sourced)
  # Accept running|degraded exactly like probe (a) — is-system-running exits nonzero on
  # degraded, and a failed user unit must not be misdiagnosed as broken .profile wiring.
  if su - "$user" -c 'test -n "$XDG_RUNTIME_DIR" && case "$(systemctl --user is-system-running 2>/dev/null)" in running|degraded) exit 0 ;; *) exit 1 ;; esac'; then
    say "   login-wiring probe: ok"
  else
    fail "fresh login for '$user' can't reach the user bus — login-file wiring (step 1c, ${login_file##*/}) didn't take; see docs/HOST-BOOTSTRAP.md"
  fi

  print_next_steps "$user" "$ssh_ready"
}

# ------------------------------------------------------------------ user phase
user_phase() {
  say "== buzai install (user phase) — account: $(id -un), workspace: $BUZAI_WORKDIR =="

  # Running the bootstrap one-liner WITHOUT sudo doesn't error — uid selection
  # would land here and install the whole stack into your personal admin account.
  refuse_admin_account

  # Already inside a checkout? (running ./install.sh from the repo root)
  if [ -f Makefile ] && [ -d trust ] && [ -d scripts ]; then
    say "   running from a repo checkout — skipping fetch"
    exec make setup
  fi

  # An install from before #17 lives at ~/buzai, not ~/buzai-assistant. Cloning beside
  # it would leave two checkouts and a unit still serving the old one, so stop and say
  # how to move it. Only when the caller named no location and the new one does not
  # exist yet; nothing moves.
  local old="$HOME/buzai"   # where installs lived before ~/buzai-assistant
  if [ -z "$BUZAI_WORKDIR_GIVEN" ] && [ ! -e "$BUZAI_WORKDIR" ] \
    && [ -f "$old/Makefile" ] && [ -d "$old/trust" ]; then
    fail "found an existing install at ~/buzai. New installs live at ~/buzai-assistant, so the
Remote Control picker can tell the deployment from a dev checkout of the repo. Nothing was moved.

  To move it:             docs/SETUP.md, \"Moving an existing install to ~/buzai-assistant\"
  To keep it where it is: cd $old && make setup"
  fi

  # An existing EMPTY dir is fetchable (a failed earlier fetch must not deadlock re-runs);
  # an existing non-checkout, non-empty dir is refused.
  if [ -d "$BUZAI_WORKDIR" ] && [ -f "$BUZAI_WORKDIR/Makefile" ] && [ -d "$BUZAI_WORKDIR/trust" ]; then
    say "   workspace exists — continuing setup there"
  elif [ -d "$BUZAI_WORKDIR" ] && [ -n "$(ls -A "$BUZAI_WORKDIR" 2>/dev/null)" ]; then
    fail "$BUZAI_WORKDIR exists and isn't a buzai checkout — refusing to touch it (set BUZAI_WORKDIR to use another path)"
  else
    if command -v git >/dev/null 2>&1; then
      say "   cloning $BUZAI_REPO ($BUZAI_REF)"
      git clone --depth 1 --branch "$BUZAI_REF" "$BUZAI_REPO.git" "$BUZAI_WORKDIR" 2>/dev/null \
        || git clone --depth 1 --branch "$BUZAI_REF" "$BUZAI_REPO" "$BUZAI_WORKDIR"
      # A --depth/--branch clone never records origin/HEAD, and Remote Control reads it to
      # tag sessions with a branch: without it every start warns about "default-branch
      # evidence". `-a` asks the remote for its default branch; on a main install that
      # sets origin/HEAD. A branch clone fetches only that branch, so there is no
      # origin/main to point at and this fails, quietly, changing nothing. Best effort.
      git -C "$BUZAI_WORKDIR" remote set-head origin -a >/dev/null 2>&1 || true
    else
      say "   git not found — fetching tarball"
      mkdir -p "$BUZAI_WORKDIR"
      curl -fsSL "$BUZAI_REPO/archive/refs/heads/$BUZAI_REF.tar.gz" \
        | tar -xz --strip-components=1 -C "$BUZAI_WORKDIR"
    fi
  fi

  cd "$BUZAI_WORKDIR"
  exec make setup
}

# ----------------------------------------------------------------- setup phase
# The step runner behind `make setup`. Shell-first by design: each step is an
# inline postcondition probe + action. A satisfied probe skips the step; a step
# needing a human prints the exact command and exits 0 — re-running `make setup`
# resumes past it once its postcondition (or marker) holds. Re-runs are the
# resumption mechanic, not extra "manual steps".
#
# Probe table (docs/SETUP.md is the reference the pauses point into):
#   claude-install   -> command -v claude
#   auth (PAUSE)     -> ~/.claude/.credentials.json non-empty
#   connectors (PAUSE, optional) -> marker .buzai/setup-connectors-done (no local artifact exists)
#   venv             -> .venv/bin/python executable
#   trust-levels (optional, never pauses) -> marker .buzai/setup-trust-levels-done; no TTY skips
#   test             -> run every time (cheap)
#   trust-install    -> hooks present in .claude/settings.json
#   prime-consent (PAUSE) -> remoteDialogSeen in ~/.claude.json (marker .buzai/setup-consent-done overrides)
#   service-install  -> unit file present AND serving this checkout (else refuse)
#   service-start    -> systemctl --user is-active
#   liveness         -> the success criterion: PID-scoped relay socket, never just "is-active"

step()   { printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
# Where the make verbs run, shown the way the owner would type it. The one-liner runs
# setup in a child shell (curl | bash cannot cd its parent), so the owner's own shell is
# still outside the checkout when a pause hands control back: name the directory every
# time rather than print a bare `make auth` that fails with "No rule to make target".
checkout_display() {
  case "$PWD" in
    "$HOME"/*) printf '~%s' "${PWD#"$HOME"}" ;;
    *) printf '%s' "$PWD" ;;
  esac
}

pause_exit() {
  printf '\n%s\n\nWhen done, resume setup — it picks up where it left off:\n\n    cd %s\n    make setup\n' \
    "$*" "$(checkout_display)"
  exit 0
}

# Marker-confirmed step: no probeable local artifact exists, so completion is
# recorded in a gitignored marker. At a TTY we ask; piped, we print and exit.
consent_recorded() {
  # The Remote Control consent dialog, once answered, is recorded account-wide in
  # ~/.claude.json. Every other step in this driver probes; this one could not, so it
  # asked the owner a question only they could answer from memory. Measured both ways on
  # real installs: absent on a fresh account that genuinely needed priming, true on one
  # whose service then registered without it.
  #
  # The spawn mode is deliberately NOT part of this: the unit passes --spawn explicitly,
  # so only the consent itself gates registration.
  [ -x .venv/bin/python ] || return 1
  .venv/bin/python - <<'PYEOF' 2>/dev/null
import json, pathlib, sys
try:
    data = json.loads((pathlib.Path.home() / ".claude.json").read_text())
except Exception:
    sys.exit(1)
sys.exit(0 if data.get("remoteDialogSeen") is True else 1)
PYEOF
}

# The checkout the installed unit serves: its WorkingDirectory, with systemd's `%h`
# expanded. Usually unexpanded on disk — `make service-install` leaves the template's
# %h/buzai-assistant alone for a default checkout, and older units read %h/buzai — so
# the raw value would never equal a real path.
unit_workdir() {
  local dir
  dir="$(sed -n 's/^[[:space:]]*WorkingDirectory[[:space:]]*=[[:space:]]*//p' \
    "$HOME/.config/systemd/user/claude-remote.service" 2>/dev/null | tail -n 1)"
  case "$dir" in "%h"/*) dir="$HOME/${dir#%h/}" ;; esac
  printf '%s\n' "$dir"
}

# Does the installed unit serve THIS checkout? Both sides physical (`pwd -P`), as make's
# $(CURDIR) is, so a symlinked home cannot make one checkout look like two.
unit_serves_this_checkout() {
  local dir
  dir="$(unit_workdir)"
  [ -n "$dir" ] && [ "$(cd "$dir" 2>/dev/null && pwd -P)" = "$(pwd -P)" ]
}

# Step 5. Several tests feed the gate bad input on purpose, and a full transcript of the
# suite reads as a broken install to an owner who sees FAIL in it. Capture the output,
# print one line when it passes, and all of it when it does not. `make test` itself stays
# verbose for developers. The command is an argument so a test can hand in a stub.
run_tests_quietly() {
  local out counts
  if out="$("$@" 2>&1)"; then
    counts="$(printf '%s\n' "$out" | awk '/^Ran [0-9]+ tests? in /{c = c (c ? " + " : "") $2} END{print c}')"
    say "   ok — ${counts:-all} tests passed"
  else
    printf '%s\n' "$out"
    fail "the test suite failed (full output above) — setup stopped. Run 'make test' to see it again."
  fi
}

# The connectors pause. Most owners want connectors, so Enter means "connected them,
# carry on"; going without them takes a typed choice and says what is lost. A run with
# no terminal stops here, as every manual pause does, with the marker to touch.
connectors_pause() {
  local marker=".buzai/setup-connectors-done"
  if [ -f "$marker" ]; then
    say "   ok — done earlier (add or remove connectors any time at claude.ai/settings/connectors)"
    return 0
  fi
  say "   Connect the services you want the assistant to work with (Gmail, Google Calendar,"
  say "   Drive, Docs, Slack, Todoist, Dropbox and others). In any browser, on any machine:"
  say ""
  say "       https://claude.ai/settings/connectors"
  say ""
  say "   Sign in to each one there. buzai ships trust-gate rules for the common ones, and"
  say "   step 5 sets how cautious each is. Without connectors the assistant cannot read or"
  say "   act on your mail, calendar or files: it can only chat and keep its own notes."
  if [ -t 0 ]; then
    local a=""
    read -r -p "   Press Enter once they're connected (or type  skip  to go on without them): " a || a=""
    case "$a" in
      skip|SKIP|s|S)
        touch "$marker"
        say "   skipped — connect them any time, then run  make trust-levels"
        return 0 ;;
      ""|y|Y)
        touch "$marker"
        say "   ok — check they loaded with  /mcp  in a claude session here; make trust-check lists any without rules"
        return 0 ;;
    esac
    say "   (not understood: setup stops here)"
  fi
  pause_exit "(re-run  make setup  to continue — or, to record this step done by hand:
 touch $(checkout_display)/$marker)"
}

# Optional, and never a pause: a non-interactive run (no TTY) skips it without a marker,
# so it is offered again at a terminal. At a terminal, answering at all — y or the
# default N — records the marker, so a re-run of setup does not ask again; the owner
# changes levels any time with `make trust-levels`. Its failure never stops setup:
# skipping leaves every connector strict, which is the shipped default.
offer_trust_levels() {
  local marker=".buzai/setup-trust-levels-done"
  if [ -f "$marker" ]; then
    say "   ok — chosen earlier (change any time: make trust-levels)"
    return 0
  fi
  if [ ! -t 0 ]; then
    say "   skipped (no terminal) — every connector asks first; to choose later: make trust-levels"
    return 0
  fi
  say "   Every connector asks before each action (strict). You can let reads run without"
  say "   asking, per connector. Deletes, share links, money and new recipients always ask."
  local a=""
  read -r -p "   Choose a level per connector now? [y/N] " a || a=""
  case "$a" in
    y|Y) make trust-levels || say "   not changed — everything stays strict; re-run: make trust-levels" ;;
    *) say "   skipped — everything stays strict; choose any time: make trust-levels" ;;
  esac
  touch "$marker"
}

setup_phase() {
  [ -f Makefile ] && [ -d trust ] && [ -d scripts ] || fail "run from the repo root (e.g. cd ~/buzai-assistant)"
  # Same footgun as the user phase, reachable directly via `git clone` + `make setup`
  # in a personal admin account — guard this entry point too.
  refuse_admin_account
  export PATH="$HOME/.local/bin:$PATH"
  mkdir -p .buzai

  say "buzai setup — probes each step, skips what's already done, pauses only where a human is required."

  # Known trap, checked before anything else: an inference-only token silently
  # breaks Remote Control registration AND overrides the interactive login.
  if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    fail "CLAUDE_CODE_OAUTH_TOKEN is set. That token type cannot register Remote Control (the service would start 'active' but never appear at claude.ai/code) and it overrides 'claude auth login'. Unset it — in this shell and any service environment — then re-run make setup."
  fi

  step "1/10 Claude Code binary"
  if command -v claude >/dev/null 2>&1; then
    say "   ok — $(claude --version 2>/dev/null | head -1)"
  else
    say "   installing (official installer, per-user, no root)"
    curl -fsSL https://claude.ai/install.sh | bash
    export PATH="$HOME/.local/bin:$PATH"
    command -v claude >/dev/null 2>&1 \
      || fail "claude still not on PATH — run 'source ~/.profile' (or re-login) and re-run make setup"
    say "   ok — installed"
  fi

  step "2/10 Claude.ai subscription auth (manual pause #1)"
  if [ -s "$HOME/.claude/.credentials.json" ]; then
    say "   ok — credentials present"
  else
    pause_exit "Log in once, interactively:

    cd $(checkout_display)
    make auth

Claude Code asks a few one-time questions first (wording and order vary by version):

  - \"Is this a project you created or one you trust?\"  ->  Yes, I trust this folder
    (it is your own checkout)
  - \"Try the new fullscreen renderer?\"  ->  Not now  (it can break copy/paste, and
    the next steps are copy-heavy)
  - \"Select login method\"  ->  1. Claude account with subscription
    (NOT the Console/API option)

Open the printed sign-in URL in any browser, authorize, and paste the code back.
After \"Login successful\", leave Claude Code with  /exit  (or Ctrl-D twice).
Details: docs/SETUP.md §3."
  fi

  step "3/10 Managed connectors (manual pause #2)"
  connectors_pause

  step "4/10 Pinned Python venv"
  if [ -x .venv/bin/python ]; then
    say "   ok — $(.venv/bin/python --version)"
  else
    make venv
  fi

  step "5/10 Trust level per connector (optional)"
  offer_trust_levels

  step "6/10 Test suite"
  run_tests_quietly make test

  step "7/10 Trust gate wiring"
  if grep -qs 'trust/bin/gate' .claude/settings.json; then
    say "   ok — hooks present in .claude/settings.json"
  else
    make trust-install
    say "   note: hooks load at session start — if you had an interactive claude session open here, restart it."
  fi

  step "8/10 Remote Control consent prime (manual pause #3)"
  # Probed, not asked: consent_recorded reads the flag Claude Code sets once the owner
  # answers the dialog, so a plain stop is enough and the re-run sees the result. The
  # marker stays as a by-hand override, in case a Claude Code release moves that flag
  # and the probe stops seeing a consent that was given.
  if consent_recorded || [ -f .buzai/setup-consent-done ]; then
    say "   ok — Remote Control consent recorded"
  else
    pause_exit "Remote Control needs a one-time consent that only you can give, in an interactive
session. Without it the service starts but never shows up at claude.ai/code.

    cd $(checkout_display)
    make prime-consent

Answer  y  to \"Enable Remote Control? (y/n)\" (the only prompt). Check that the session
appears at claude.ai/code, signed into the same account, then stop it with Ctrl-C.
Details: docs/SETUP.md §6.

(If setup still stops here after you have done this, record it by hand:
 touch $(checkout_display)/.buzai/setup-consent-done)"
  fi

  step "9/10 Always-on service"
  if [ -f "$HOME/.config/systemd/user/claude-remote.service" ]; then
    # Present is not enough: after a move, or with two checkouts on the host, the unit
    # can serve another one. Refuse rather than reinstall: repointing a working service
    # at a checkout the owner did not mean to deploy is worse than asking.
    unit_serves_this_checkout || fail "the installed unit serves $(unit_workdir), not this checkout ($(pwd -P)).
If this checkout is the one to deploy:  make service-install && make service-restart
Moved from ~/buzai? docs/SETUP.md, \"Moving an existing install to ~/buzai-assistant\""
    say "   ok — unit installed for this checkout"
  else
    # FROM_SETUP silences service-install's consent reminder: step 7 checked it, and
    # the service is started on the next line.
    make service-install FROM_SETUP=1
  fi
  if systemctl --user is-active --quiet claude-remote; then
    say "   ok — service active"
  else
    make service-start
    sleep 3
  fi

  step "10/10 Liveness (the real success check — not just 'active')"
  if make liveness; then
    say ""
    say "Setup complete. First use: attach from claude.ai/code or the Claude mobile app's"
    say "Code tab, signed into the SAME account — the session appears by account discovery."
    say ""
    say "Things to try first (each read asks for approval: pick 'Allow once', never"
    say "'don't ask again'):"
    say "  \"What's on my calendar today?\""
    say "  \"Remember that <something you want it to know>.\"   (needs 'make hub-init' once)"
    say "  \"What changed?\"   — review what it recorded, approve or reject by number"
    say "A short first session: docs/GETTING-STARTED.md"
    say ""
    say "Then verify end to end, from the checkout:  cd $(checkout_display) && make smoke"
    say "(and docs/SMOKE-TEST.md)."
  else
    fail "service is up but NOT-LIVE (no relay socket). Most common cause: the consent
prime (step 8) wasn't actually completed — re-run 'make prime-consent', confirm the
session at claude.ai/code, then 'make service-restart' and 'make liveness'.
More: docs/TROUBLESHOOTING.md"
  fi
}

# ------------------------------------------------------------- uninstall phase
# `curl … | sudo bash -s -- --uninstall`, or `make uninstall`. Removes the service
# account and everything in its home: the checkout, the hub store if it lives there,
# credentials, the user service. Doing this by hand failed three ways: userdel refused
# while the account's processes were still exiting (pkill signals, it does not wait), the
# procps on some hosts has no `pkill -w`, and an open `sudo -u buzai -i` shell ignores
# SIGTERM, so a wait loop with no bound hung forever. It never touches any remote.

# Run a command as the account. A function so the tests can stand in for it.
as_account() {
  local user="$1"
  shift
  runuser -u "$user" -- "$@"
}

# The things that make an account the wrong one to delete. Removing a home cannot be
# undone, and BUZAI_USER is one typo away from the owner's own account.
uninstall_refuses_account() {
  local user="$1" home="$2" f found=""
  if [ "$(id -u "$user")" -eq 0 ]; then
    fail "'$user' is root — refusing to remove it"
  fi
  if [ "$(id -u "$user")" -lt 1000 ]; then
    fail "'$user' is a system account (uid below 1000), which a buzai service account never is — refusing to remove it"
  fi
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" = "$user" ]; then
    fail "'$user' is the account running this uninstall — refusing to remove it"
  fi
  if id -nG "$user" | tr ' ' '\n' | grep -qxE 'sudo|wheel|admin|google-sudoers'; then
    fail "'$user' is in an admin group, which a buzai service account never is — refusing to remove it"
  fi
  # BUZAI_USER is one typo from a person's account, and with BUZAI_UNINSTALL_YES=1 nothing
  # else stands between the typo and their home. Remove only an account buzai set up: the
  # bootstrap's login-file line (present even before setup), a checkout, or the unit.
  for f in "$home/.config/systemd/user/claude-remote.service" \
    "$home/buzai-assistant/install.sh" "$home/buzai/install.sh"; do
    [ -e "$f" ] && found=1
  done
  for f in "$home/.bash_profile" "$home/.bash_login" "$home/.profile"; do
    grep -qsF '# wire the per-user systemd bus for `systemctl --user`' "$f" && found=1
  done
  [ -n "$found" ] || fail "'$user' shows no sign of a buzai install (no bootstrap line in its login file, no checkout, no claude-remote unit) — refusing to remove it"
}

# Would removing the home lose hub work? Asked the way the project answers it: as the
# account, through its own checkout (scripts/hub_paths.py), with the BUZAI_HUBS_DIR the
# unit sets, since that is where the override belongs. Then the durability readers the
# service preflight uses, plus git's own count of commits on no remote branch.
# Exit 0: nothing would be lost. 3: something would (listed). Anything else: can't tell.
hub_unpushed_check() {
  local user="$1" home="$2" workdir hubs_env
  workdir="$(HOME="$home" unit_workdir)"
  [ -n "$workdir" ] || workdir="$home/buzai-assistant"
  hubs_env="$(sed -n 's/^[[:space:]]*Environment[[:space:]]*=[[:space:]]*BUZAI_HUBS_DIR=//p' \
    "$home/.config/systemd/user/claude-remote.service" 2>/dev/null | tail -n 1)"
  case "$hubs_env" in "%h"/*) hubs_env="$home/${hubs_env#%h/}" ;; esac
  if [ ! -x "$workdir/.venv/bin/python" ] || [ ! -f "$workdir/scripts/hub_paths.py" ]; then
    if [ -z "$hubs_env" ] && [ ! -e "$home/hubs" ]; then
      say "   hub store: none at $home/hubs"
      return 0
    fi
    say "   hub store: cannot check it — there is no checkout with a venv at $workdir to ask"
    return 2
  fi
  (cd / && as_account "$user" env HOME="$home" BUZAI_HUBS_DIR="$hubs_env" \
    "$workdir/.venv/bin/python" - "$workdir") <<'PYEOF'
import sys
from datetime import UTC, datetime

sys.path.insert(0, sys.argv[1])
from scripts.hub_init import git
from scripts.hub_paths import HubPathError, hub_dir
from scripts.secrets_preflight import (
    backlog_warning,
    dirty_warning,
    inspect_hub,
    stale_remote_warning,
)

try:
    location = hub_dir()
except HubPathError as e:
    print(f"   hub store: cannot resolve it: {e}")
    sys.exit(2)
hub = location.path
print(f"   hub store: {location}")
state = inspect_hub(hub)
now = datetime.now(UTC)
problems = []
if state.exists and not state.is_repo and any(hub.iterdir()):
    problems.append(f"{hub} holds files but is not a git repository, so none of it is off-box")
if state.is_repo:
    found = (
        stale_remote_warning(hub, state, now, 0),
        backlog_warning(state, now),
        dirty_warning(hub, state),
    )
    problems += [w for w in found if w]
    if state.inspect_error:
        problems.append(f"cannot read the hub store: {state.inspect_error}")
    if state.remotes:
        r = git(["-C", str(hub), "rev-list", "--count", "--branches", "--not", "--remotes"])
        if r.returncode != 0:
            problems.append(f"cannot count unpushed commits in {hub}: {r.stderr.strip()}")
        elif int(r.stdout.strip() or 0) > 0:
            problems.append(
                f"{r.stdout.strip()} commit(s) in {hub} are on no remote branch; "
                "`make hub-push` pushes them"
            )
for problem in problems:
    print(f"     - {problem}")
sys.exit(3 if problems else 0)
PYEOF
}

# Ask before removing anything. The script usually arrives on a pipe (curl | sudo bash),
# so stdin is the script itself and the answer is read from the terminal. With no
# terminal and no BUZAI_UNINSTALL_YES=1 there is nobody to ask, so it refuses.
confirm_uninstall() {
  local user="$1" home="$2" answer=""
  say "This removes the account '$user' and everything it holds:"
  say "   - its home, $home: the checkout, its Claude credentials, and the hub store"
  say "     if it lives there"
  say "   - its user service (claude-remote) and linger"
  say "   Nothing is removed from any remote, or from claude.ai/code."
  if [ "${BUZAI_UNINSTALL_YES:-0}" = "1" ]; then
    say "   BUZAI_UNINSTALL_YES=1 — not asking"
    return 0
  fi
  if ! { : </dev/tty; } 2>/dev/null; then
    fail "no terminal to confirm on, so nothing was removed. To remove '$user' without being asked, set BUZAI_UNINSTALL_YES=1."
  fi
  printf "Type the account name to remove it: " >/dev/tty
  read -r answer </dev/tty || answer=""
  [ "$answer" = "$user" ] || fail "not confirmed — nothing was removed"
}

# Wait up to $2 seconds until no process of the account remains. Polls rather than trust
# a signal to have landed, and is bounded: an interactive shell ignores SIGTERM.
wait_for_no_processes() {
  local user="$1" seconds="$2" i=0
  while pgrep -u "$user" >/dev/null 2>&1; do
    [ "$i" -lt "$seconds" ] || return 1
    sleep 1
    i=$((i + 1))
  done
}

# Stop everything the account runs: the service first, so it exits the way it is meant
# to, then its login sessions, then whatever is left — SIGTERM, then SIGKILL.
stop_account() {
  local user="$1" uid="$2"
  loginctl disable-linger "$user" >/dev/null 2>&1 || true
  if [ -d "/run/user/$uid" ]; then
    as_account "$user" env XDG_RUNTIME_DIR="/run/user/$uid" \
      systemctl --user stop claude-remote >/dev/null 2>&1 || true
  fi
  loginctl terminate-user "$user" >/dev/null 2>&1 || true
  pkill -TERM -u "$user" >/dev/null 2>&1 || true
  if ! wait_for_no_processes "$user" 5; then
    say "   processes: still running after SIGTERM (an open shell ignores it) — sending SIGKILL"
    pkill -KILL -u "$user" >/dev/null 2>&1 || true
    wait_for_no_processes "$user" 10 \
      || fail "processes of '$user' are still running after SIGKILL, so nothing was removed. See them with: ps -u $user"
  fi
  say "   processes: none left"
}

# What is left after userdel. Each check names what it found, so a partial removal says
# what to clean up rather than just "failed".
verify_removed() {
  local user="$1" uid="$2" home="$3" left="" i
  if getent passwd "$user" >/dev/null 2>&1; then left="$left
   - the account '$user'"; fi
  if getent group "$user" >/dev/null 2>&1; then left="$left
   - the group '$user' (another account may still use it: getent group $user)"; fi
  if [ -e "$home" ]; then left="$left
   - the home $home"; fi
  if [ -e "/var/lib/systemd/linger/$user" ]; then left="$left
   - linger (/var/lib/systemd/linger/$user)"; fi
  # systemd removes the runtime dir once the account's last session is gone: allow a moment
  for i in 1 2 3 4 5; do
    [ -e "/run/user/$uid" ] || break
    sleep 1
  done
  if [ -e "/run/user/$uid" ]; then left="$left
   - the runtime dir /run/user/$uid"; fi
  if [ -n "$left" ]; then
    fail "removed what it could of '$user', but this is still here:$left"
  fi
  say "   verified: no account, group, home, linger or runtime dir left for '$user'"
}

# The hub check's verdict, turned into go or stop. Unpushed work, or a store that could
# not be checked, stops the uninstall unless BUZAI_UNINSTALL_DISCARD_HUBS=1 says to
# discard it.
hub_check_allows_removal() {
  local user="$1" rc="$2" why
  [ "$rc" -eq 0 ] && return 0
  why="the hub store holds work that is not on its remote (listed above)"
  [ "$rc" -eq 3 ] || why="the hub store could not be checked for unpushed work"
  if [ "${BUZAI_UNINSTALL_DISCARD_HUBS:-0}" = "1" ]; then
    say "   $why — BUZAI_UNINSTALL_DISCARD_HUBS=1, removing anyway"
    return 0
  fi
  fail "$why. Removing the account deletes it for good, so nothing was removed.
Push it first (as $user: make hub-push), or re-run with BUZAI_UNINSTALL_DISCARD_HUBS=1 to discard it."
}

uninstall_phase() {
  local user="$1" uid home rc=0
  say "== buzai uninstall — service account: $user =="
  if ! id -u "$user" >/dev/null 2>&1; then
    say "   no account named '$user' — nothing to remove"
    return 0
  fi
  uid="$(id -u "$user")"
  home="$(getent passwd "$user" | cut -d: -f6)"
  uninstall_refuses_account "$user" "$home"

  hub_unpushed_check "$user" "$home" || rc=$?
  hub_check_allows_removal "$user" "$rc"
  confirm_uninstall "$user" "$home"
  stop_account "$user" "$uid"
  # userdel can exit nonzero for things that are not failures (no mail spool, say);
  # what is actually left is what verify_removed reports.
  userdel -r "$user" 2>&1 | sed 's/^/   userdel: /' || true
  verify_removed "$user" "$uid" "$home"
  say ""
  say "Removed '$user'. Remote Control environments this instance registered stay listed at"
  say "claude.ai/code until you remove them there. The hub store's remote, if it had one,"
  say "is untouched."
}

# ---------------------------------------------------------------------- entry
case "${1:-}" in
  --setup)
    setup_phase
    ;;
  --uninstall)
    [ "$(id -u)" -eq 0 ] \
      || fail "--uninstall needs root:  curl -fsSL ${BUZAI_REPO}/raw/${BUZAI_REF}/install.sh | sudo bash -s -- --uninstall"
    uninstall_phase "$BUZAI_USER"
    ;;
  *)
    if [ "$(id -u)" -eq 0 ]; then
      root_phase "$BUZAI_USER"
    else
      user_phase
    fi
    ;;
esac
