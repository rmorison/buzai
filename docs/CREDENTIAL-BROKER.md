# Credential brokers: API access the trust gate can see

The trust gate classifies every tool call by name. It can tell a calendar read from a
mail send, check recipients, and count risky combinations. But a script run through Bash
looks like "Bash" to it, whatever the script does with a token. And a token file the
assistant's account can read is usable from any Bash command, including one steered by
an injected email, whatever your trust settings say.

So **don't give the assistant's account a credential it can read.** Give the credential
to a separate Unix user, and let the assistant reach it only through a small MCP server
running as that user. That's a credential broker.

```
buzai (assistant)  ──ssh, forced command──▶  broker user (holds the token)
  sees: mcp__xero__list_invoices              runs: broker_mcp.py, a fixed tool list
```

`make doctor` and the service preflight check the pieces:
- **Passwordless sudo** for the service account blocks start, because root can read any
  broker's credential.
- **A credential file the service account can read** is listed as a warning, naming each
  path.

## When to use one

Use a broker for anything that's a direct API credential. That covers:
- service-account keys and OAuth refresh tokens;
- API keys and personal access tokens;
- mail passwords;
- sync tools' tokens.

claude.ai connectors don't need one, because their tokens stay with Claude. Local MCP
servers that run as the service account and read a token from
`~/.config/buzai/secrets/*.env` are the "at your own risk" path in SETUP.md. The token is
readable there, so prefer a broker for anything that can send, share or delete.

Jobs that run unattended, with no assistant in the loop, stay outside this pattern:
backups, health alerts. Give each one its own narrow credential under its own user or
unit, never the assistant's.

## A mailbox over IMAP, read-only

This one ships ready to install. The assistant gets three tools: list folders, search, and
read a message. It can't send, delete, move or mark anything, or download attachments.

1. **As an admin, from a checkout of this repo,** run the installer:
   ```bash
   sudo deploy/broker/install-imap.sh
   ```
   It asks for the mail server, port, login, folders and password, then creates the
   `buzai-mail` account, installs the server and tests the login. The server needs TLS
   (usually port 993) with a certificate that matches its name.
2. **As the service account,** run the commands it prints: `claude mcp add …`, then
   `make trust-classify SERVER=mail`, `make trust-levels` and `make service-restart`. In
   `trust-classify`, all three tools are reads, and the content is written by other people.

| What | Where | Who can read it |
|---|---|---|
| Password | `~buzai-mail/.secrets/imap-password` | `buzai-mail` and root |
| Server, login, folders | `~buzai-mail/imap.json` | `buzai-mail` and root |
| Log of every call, search terms included | `~buzai-mail/broker-audit.jsonl` | `buzai-mail` and root |
| The assistant's ssh key, which can only start the broker | `~buzai/.ssh/mail_broker` | `buzai` and root |
| The server's code | `/usr/local/lib/buzai-mail/` | everyone; only root can change it |

- **Use an app password limited to IMAP**, if your mail server offers them. "Read-only"
  is enforced by the broker. An ordinary mailbox password can usually send mail too.
- **Start with `INBOX`.** Whatever folders you allow include password-reset and sign-in
  mail that lands there.
- **To change the password or folders, or to update the code,** run the installer again.
- **To check it,** run this as an admin:
  ```bash
  sudo -u buzai-mail -H python3 -I /usr/local/lib/buzai-mail/imap_mcp.py --check
  ```
- **To remove it,** run `claude mcp remove --scope user mail` and `rm ~/.ssh/mail_broker*`
  as the service account, then `sudo userdel -r buzai-mail` and
  `sudo rm -r /usr/local/lib/buzai-mail` as an admin. `make uninstall` doesn't do this.

## Setting up any other

Run these as an admin on the host. The examples use a broker named `xero`.

1. **Create the broker user.** It needs no login shell beyond ssh and no sudo.
   ```bash
   sudo useradd --system --create-home --shell /bin/sh buzai-xero
   ```
2. **Give it the credential**, readable by that user only.
   ```bash
   sudo install -d -m 700 -o buzai-xero -g buzai-xero ~buzai-xero/.secrets
   sudo install -m 600 -o buzai-xero -g buzai-xero api-token ~buzai-xero/.secrets/api-token
   ```
   Narrow the credential first. Make it read-only if the assistant only reads, and give
   it one repo, one folder or one scope. The broker limits what the assistant asks for;
   the scope limits what a stolen token could do.
3. **Install the server.** Copy `deploy/broker/broker_mcp.py`, replace the example tool
   with the operations you need, and install it as that user:
   ```bash
   sudo install -m 755 -o buzai-xero -g buzai-xero my_xero_mcp.py ~buzai-xero/broker_mcp.py
   ```
   Write each tool to do one thing. Check its arguments against an allowlist, annotate
   it honestly (`readOnlyHint`, `destructiveHint`), and never return the token.
4. **Let the assistant in through a forced command only.** As the service account,
   make a key for this broker:
   ```bash
   sudo -u buzai install -d -m 700 ~buzai/.ssh
   sudo -u buzai ssh-keygen -t ed25519 -N '' -f ~buzai/.ssh/xero_broker -C xero-broker
   ```
   Then add its public half to the broker's `authorized_keys`, restricted to running the
   server:
   ```bash
   sudo install -d -m 700 -o buzai-xero -g buzai-xero ~buzai-xero/.ssh
   echo "command=\"BROKER_ALLOW=... python3 ~/broker_mcp.py\",restrict $(sudo cat ~buzai/.ssh/xero_broker.pub)" \
     | sudo tee -a ~buzai-xero/.ssh/authorized_keys
   ```
   The broker's `.ssh` directory must be mode 700, owned by `buzai-xero`. `restrict`
   turns off port forwarding, agent forwarding and PTYs. The forced command ignores
   whatever command the client asks for.
5. **Register it with Claude Code**, as the service account:
   ```bash
   claude mcp add --scope user xero -- ssh -i ~/.ssh/xero_broker -o IdentitiesOnly=yes \
     -o BatchMode=yes -o StrictHostKeyChecking=accept-new buzai-xero@localhost
   ```
6. **Classify its tools** for the gate, then pick a level:
   ```bash
   make trust-classify SERVER=xero
   make trust-levels
   ```

## What the gate then knows

Each broker tool is a named tool, like `mcp__xero__list_invoices`. So the gate can do
everything it does for a claude.ai connector:
- classify it as a read, a change others can see, or a send;
- check its recipients;
- count it toward the risky read-untrusted-then-send combination;
- record it in the audit log;
- let `trust-levels` promote its reads.

The broker keeps its own log of each call (`BROKER_AUDIT_LOG`), readable by the broker
user only.

## What it doesn't cover

- **Root.** Anyone with root on the host, including an account with passwordless sudo,
  can read every broker's credential. That's why the preflight refuses sudo for the
  service account.
- **The broker's own tools.** The service account holds the ssh key, so a Bash command
  could call the broker directly, past the tool classification. Bash running `ssh` asks
  first, and it could do only what the broker's tools do.
- **Side effects outside a tool call.** A git hook that publishes on commit, or a timer
  that sends mail, acts without the gate seeing it. Keep those out of the assistant's
  account, or keep them to fixed targets with no untrusted input.
