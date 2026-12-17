#!/usr/bin/env bash
# Install the read-only IMAP broker (docs/CREDENTIAL-BROKER.md). Run by an admin:
#
#   sudo deploy/broker/install-imap.sh
#
# It asks for the mail server, login, folders and password (not shown as you type), then:
#   - creates the broker's own account, which alone can read the password;
#   - installs the server where neither account can change it;
#   - lets the assistant's account in by ssh, for this one command only;
#   - logs in to check it works.
# Run it again to change the password or settings, or after an update to refresh the code.
set -euo pipefail

service="${BUZAI_USER:-buzai}"
broker="${BUZAI_MAIL_USER:-buzai-mail}"
lib="/usr/local/lib/$broker"
src="$(cd "$(dirname "$0")" && pwd)"

die() { echo "install-imap: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run it with sudo"
for name in "$service" "$broker"; do
  [[ "$name" =~ ^[a-z][a-z0-9_-]*$ ]] || die "'$name' is not a valid account name"
done
[ "$service" != "$broker" ] || die "the broker needs its own account"
getent passwd "$service" >/dev/null || die "no account '$service' (set BUZAI_USER)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "python3 3.11+ is needed"
command -v ssh-keygen >/dev/null || die "the OpenSSH client is needed"

if getent passwd "$broker" >/dev/null; then
  # Only ever take over an account this script made.
  [ -d "$lib" ] || die "an account '$broker' already exists and isn't a mail broker"
fi

read -r -p "Mail server (IMAP over TLS): " host
read -r -p "Port [993]: " port
read -r -p "Login: " user
read -r -p "Folders the assistant may read, comma-separated, or * for all [INBOX]: " folders
IFS= read -r -s -p "Password (not shown): " password
echo
[ -n "$host" ] && [ -n "$user" ] && [ -n "$password" ] || die "server, login and password are required"
config="$(python3 - "$host" "${port:-993}" "$user" "${folders:-INBOX}" <<'PY'
import json, sys
host, port, user, folders = sys.argv[1:]
names = [f.strip() for f in folders.split(",") if f.strip()]
print(json.dumps({"host": host, "port": int(port), "user": user, "folders": names}, indent=2))
PY
)" || die "the port must be a number"

install -d -m 755 "$lib"
getent passwd "$broker" >/dev/null || useradd --system --create-home --shell /bin/sh "$broker"
home="$(getent passwd "$broker" | cut -d: -f6)"
service_home="$(getent passwd "$service" | cut -d: -f6)"
install -m 644 "$src/broker_mcp.py" "$src/imap_mcp.py" "$lib/"

# Everything under either home is written as that home's owner, never as root.
as() { local who="$1"; shift; (cd / && runuser -u "$who" -- "$@"); }
chmod 700 "$home"
as "$broker" sh -c 'umask 077; mkdir -p "$1/.secrets" "$1/.ssh"; cat >"$1/.secrets/imap-password"' \
  sh "$home" <<<"$password"
unset password
as "$broker" sh -c 'umask 077; cat >"$1/imap.json"' sh "$home" <<<"$config"

key="$service_home/.ssh/mail_broker"
as "$service" sh -c 'umask 077; mkdir -p "$1/.ssh"; [ -f "$2" ] || ssh-keygen -q -t ed25519 -N "" -C mail-broker -f "$2"' \
  sh "$service_home" "$key"
public="$(as "$service" ssh-keygen -y -f "$key")"
as "$broker" sh -c 'umask 077; cat >"$1/.ssh/authorized_keys"' sh "$home" \
  <<<"restrict,from=\"127.0.0.1,::1\",command=\"python3 -I $lib/imap_mcp.py\" $public"

echo "Checking the login..."
as "$broker" env HOME="$home" python3 -I "$lib/imap_mcp.py" --check \
  || die "installed, but the check failed. Fix the cause and run this again."

cat <<DONE

Installed. Now, as $service, register it and choose what it may do unasked:

  claude mcp add --scope user mail -- ssh -i ~/.ssh/mail_broker -o IdentitiesOnly=yes \\
    -o BatchMode=yes -o StrictHostKeyChecking=accept-new $broker@localhost
  make trust-classify SERVER=mail     # all three tools are reads; yes, others write the content
  make trust-levels
  make service-restart
DONE
