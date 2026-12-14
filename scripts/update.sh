#!/usr/bin/env bash
# make update — pull the latest buzai into this checkout and restart the service.
#
# Steps, each stopping the run on failure:
#   1. refuse root, a branch other than main, or local edits to tracked files
#   2. git pull --ff-only origin main  (only tracked files change: settings.json,
#      audit/, .venv/, .buzai/ and *.local.toml are untracked and left alone)
#   3. make test         — the new gate must pass its own suite
#   4. make trust-install — idempotent; picks up new hook settings defaults
#   5. make service-restart, then wait for liveness (only if the unit is installed)
#
# Hooks run straight from this checkout, so the pulled gate code is in force from step 2
# on. A test failure says so and prints the command to go back.
#
# MAKE, BUZAI_UPDATE_REMOTE, BUZAI_UPDATE_BRANCH and BUZAI_LIVENESS_TRIES are seams for
# the tests.
set -euo pipefail

MAKE="${MAKE:-make}"
REMOTE="${BUZAI_UPDATE_REMOTE:-origin}"
BRANCH="${BUZAI_UPDATE_BRANCH:-main}"
TRIES="${BUZAI_LIVENESS_TRIES:-12}"
UNIT="${HOME}/.config/systemd/user/claude-remote.service"

say() { printf '%s\n' "$*"; }
fail() { printf 'update: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || fail "run this as the service user, never root (root-run git here can run buzai-controlled hooks as root)."
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "not a git checkout: run it from the top of the buzai checkout."

branch="$(git symbolic-ref --quiet --short HEAD || echo '(detached)')"
[ "$branch" = "$BRANCH" ] || fail "this checkout is on '$branch', not '$BRANCH'. Switch back first:  git switch $BRANCH"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  git status --short --untracked-files=no >&2
  fail "tracked files have local changes (above); a pull could clash with them. Commit, stash or discard them first. Your local settings files are untracked and need nothing."
fi

old="$(git rev-parse HEAD)"
say "== pull: $REMOTE/$BRANCH =="
git pull --ff-only --quiet "$REMOTE" "$BRANCH" || fail "the pull did not fast-forward. Nothing changed; see the git message above."
new="$(git rev-parse HEAD)"
if [ "$old" = "$new" ]; then
  say "   already up to date ($(git log -1 --format='%h %s'))"
  say "   nothing to restart."
  exit 0
fi
say "   $(git rev-list --count "$old..$new") new commit(s):"
git log --format='     %h %s' --first-parent "$old..$new" | head -20

say "== test =="
if ! out="$("$MAKE" test 2>&1)"; then
  printf '%s\n' "$out"
  fail "the test suite failed on the new code (output above). The service was NOT restarted, but the gate hooks already run the new code. To go back:  git reset --hard ${old:0:12}"
fi
counts="$(printf '%s\n' "$out" | awk '/^Ran [0-9]+ tests? in /{c = c (c ? " + " : "") $2} END{print c}')"
say "   ok — ${counts:-all} tests passed"

say "== trust-install =="
"$MAKE" --no-print-directory trust-install >/dev/null || fail "make trust-install failed; run it by hand to see why."
say "   ok — hooks in place"

say "== restart =="
if [ ! -f "$UNIT" ]; then
  say "   no service installed here (make service-install) — skipped"
  exit 0
fi
"$MAKE" --no-print-directory service-restart >/dev/null || fail "make service-restart failed:  make service-status"
for i in $(seq "$TRIES"); do
  if "$MAKE" --no-print-directory -s liveness >/dev/null 2>&1; then
    say "   LIVE — updated ${old:0:7} → ${new:0:7}"
    exit 0
  fi
  [ "$i" -lt "$TRIES" ] && sleep 5
done
fail "restarted, but not LIVE yet after $((TRIES * 5))s. Check:  make liveness  and  make service-status"
