# buzai — setup & operate front door.
#
# This is a TASK RUNNER, not a build system: the targets are .PHONY verbs that wrap
# the helper scripts and lifecycle commands documented in docs/SETUP.md. `make help`
# is the index. The verifiable steps (venv, trust-install, trust-check, service-*) are
# deterministic; the irreducibly-interactive ones (auth, prime-consent) drop you into
# the real command — the docs carry the answers to give.
#
# All paths are relative to the repo root (trust/, scripts/, deploy/), so run `make`
# from the top of your clone.
#
# Verb NAMES are public API — keep them stable. Recipes may evolve.

# `claude` and `uv` install into ~/.local/bin, which a LOGIN shell adds to PATH via
# .profile. A non-login shell does not: `ssh host 'make auth'` died with
# "claude: No such file or directory". `make setup` was unaffected because its own phase
# exports this, which is precisely what made the failure look situational. Set it once
# here so every verb works however the shell was started.
export PATH := $(HOME)/.local/bin:$(PATH)

NAME    ?= buzai-assistant
# The unit serves the checkout `make service-install` runs in. A fixed default would point
# an existing install that pulls and re-installs at a directory that does not exist.
WORKDIR ?= $(CURDIR)
PY      := .venv/bin/python
SYSTEMD_USER := $(HOME)/.config/systemd/user
UNIT    := $(SYSTEMD_USER)/claude-remote.service

.DEFAULT_GOAL := help

# `audit` MUST be .PHONY — a live workspace has an `audit/` directory, and without this
# Make would treat the target as a satisfied file and skip the recipe.
.PHONY: help bootstrap uninstall setup claude-install venv test trust-install trust-check \
        trust-classify trust-promote trust-demote trust-levels trust-review hub-init \
        hub-remote-check hub-push hub-review liveness audit doctor smoke env-url auth \
        prime-consent service-install service-start service-stop service-restart \
        service-status update lint dev

help: ## Show this help
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) \
	  | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

# --- build / setup ------------------------------------------------------------

bootstrap: ## Host bootstrap (root phase of install.sh): create service user, linger, XDG wiring — needs sudo
	sudo $(if $(BUZAI_COPY_SSH_KEYS),BUZAI_COPY_SSH_KEYS=$(BUZAI_COPY_SSH_KEYS)) BUZAI_USER=$(or $(BUZAI_USER),buzai) bash install.sh

# One sudo for the whole removal: sudo-rs asks for the password again for each `sudo` on
# a command line, so a cleanup written as several prompts repeatedly. Only the variables
# that were set are passed on.
uninstall: ## Remove the service account, its home and its service (asks first) — needs sudo
	sudo BUZAI_USER=$(or $(BUZAI_USER),buzai) \
	  $(if $(BUZAI_UNINSTALL_YES),BUZAI_UNINSTALL_YES=$(BUZAI_UNINSTALL_YES)) \
	  $(if $(BUZAI_UNINSTALL_DISCARD_HUBS),BUZAI_UNINSTALL_DISCARD_HUBS=$(BUZAI_UNINSTALL_DISCARD_HUBS)) \
	  bash install.sh --uninstall

setup: ## Drive the whole setup; probes skip done steps, pauses only at the 3 manual ones (re-run to resume)
	bash install.sh --setup

claude-install: ## Install Claude Code (official installer) if not already present
	@command -v claude >/dev/null 2>&1 && claude --version \
	  || { curl -fsSL https://claude.ai/install.sh | bash; echo "now: source ~/.profile  (or re-login) so PATH picks it up"; }

venv: ## Create the pinned .venv (uv) — zero deps, just the interpreter
	{ command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh; } && \
	  export PATH="$$HOME/.local/bin:$$PATH" && \
	  uv venv --python $$(cat .python-version) .venv
	@echo "venv ready -> $(PY) $$($(PY) --version)"

test: ## Run the full test suite (trust gate + scripts)
	$(PY) -m unittest discover -t . -s trust/tests -p 'test_*.py'
	$(PY) -m unittest discover -t . -s scripts/tests -p 'test_*.py'

trust-install: ## Merge the trust-gate hooks into .claude/settings.json + lock audit/ (idempotent)
	$(PY) scripts/install_hooks.py
	mkdir -p audit && chmod 700 audit
	@echo "trust gate wired; RESTART your claude session so the hooks load (settings are snapshotted at session start)"

trust-check: ## Validate trust-gate config parses + the gate self-test passes
	$(PY) scripts/trust_check.py

# The only writers of trust/config/policy.local.toml besides your own editor. The assistant
# may PRINT one of these commands (/trust-review does) but never runs it: you run it, in
# your own terminal. Named arguments only, so the command reads plainly; the script refuses
# always-gate classes, unmapped tools and unknown levels whatever the command line says.
# The script accepts plain names only (letters, digits, _ - .); read a pasted command
# before running it, as you would any other.
trust-promote: ## Loosen one action class (you run this): CLASS=… LEVEL=auto|notify|review [TOOLS=a,b] [YES=1]
	$(PY) scripts/trust_promote.py promote --class '$(CLASS)' --level '$(LEVEL)' --tools '$(TOOLS)' $(if $(YES),--yes)

trust-demote: ## Tighten one action class (no confirmation): CLASS=… [LEVEL=review|notify] [TOOLS=a,b]
	$(PY) scripts/trust_promote.py demote --class '$(CLASS)' --level '$(or $(LEVEL),review)' --tools '$(TOOLS)'

trust-classify: ## Classify a local MCP server's tools for the gate (interactive): [SERVER=…] [TOOLS_FILE=…]
	$(PY) scripts/trust_classify.py --server '$(SERVER)' --tools-file '$(TOOLS_FILE)'

trust-levels: ## Pick strict / balanced / relaxed per connector (interactive; re-run any time)
	$(PY) scripts/trust_levels.py

trust-review: ## Read-only: what the gate keeps asking about, with the trust-promote command for each
	$(PY) scripts/trust_review.py

hub-init: ## Create + seed the private hub repo outside the checkout (idempotent; stops before the remote)
	$(PY) scripts/hub_init.py

hub-remote-check: ## Prove the hub remote is PRIVATE (anonymous readability probe) before anything is pushed
	$(PY) scripts/hub_remote.py

# Run this at service start: an expired token or an offline box leaves commits durable
# locally but not off-box, and the backlog is only drained by a write or by this verb.
# The review dispositions ride a notes ref, which `git push` does not carry on its own —
# hence the second call. It is chained with && deliberately: if the commits could not be
# pushed (unreachable, or a remote that failed the privacy probe), the notes must not go
# either.
hub-push: ## Retry pushing any hub commits + review dispositions that never reached the private remote
	$(PY) scripts/hub_commit.py --retry-push && $(PY) scripts/hub_review.py --push-notes

hub-review: ## Show the hub changes awaiting your review (plain language; the assistant drives the rest)
	$(PY) scripts/hub_review.py -n $(or $(N),10)

# --- service ------------------------------------------------------------------

service-install: ## Install the --user systemd unit for THIS checkout (override NAME=/WORKDIR=)
	@test -n "$(strip $(NAME))" || { echo "error: NAME must not be empty"; exit 1; }
	mkdir -p $(SYSTEMD_USER)
	cp deploy/claude-remote.service.template $(UNIT)
# $(subst &,\&,…) escapes sed's '&' (whole-match) metachar; '|' delimiter dodges the '#'
# in any %h path. NAME with '/' or WORKDIR with '|' are still unsupported (pathological).
ifneq ($(NAME),buzai-assistant)
	sed -i 's/--name buzai-assistant/--name $(subst &,\&,$(NAME))/' $(UNIT)
endif
# Match the whole %h/buzai-assistant token: its `%h/buzai` prefix alone would leave
# `-assistant` behind.
ifneq ($(WORKDIR),$(HOME)/buzai-assistant)
	sed -i 's|%h/buzai-assistant|$(subst &,\&,$(WORKDIR))|g' $(UNIT)
endif
	systemctl --user daemon-reload
	@echo "installed $(UNIT)"
ifeq ($(notdir $(WORKDIR)),buzai)
	@echo "note: this checkout is named 'buzai'. The Remote Control picker labels an environment"
	@echo "  by its directory name, so it looks the same as a dev checkout of the repo on this host."
	@echo "  See docs/SETUP.md, 'Moving an existing install to ~/buzai-assistant'."
endif
# `make setup` passes FROM_SETUP=1: it has already checked the consent and starts the
# service next, so the reminder would read as a task left over. Linger is not mentioned:
# the root-phase bootstrap enables it, and `loginctl enable-linger` needs root, which
# the service account does not have.
ifeq ($(FROM_SETUP),)
	@echo "Remote Control needs a one-time 'make prime-consent' (the #1 trap) done BEFORE"
	@echo "'make service-start' — do it now if you haven't. Then: make service-start"
	@echo "(Linger, which keeps the service running after you log out, is enabled by the host bootstrap.)"
endif

service-start: ## Enable + start the service now and on boot
	systemctl --user enable --now claude-remote

service-stop: ## Stop the service
	systemctl --user stop claude-remote

service-restart: ## Restart the service (the standard bounce)
	systemctl --user restart claude-remote

service-status: ## Show service status
	systemctl --user status claude-remote --no-pager

update: ## Pull the latest main, run the tests, refresh the hooks, restart the service
	bash scripts/update.sh

# --- health / operate ---------------------------------------------------------

liveness: ## LIVE / NOT-LIVE — is the remote-control server holding a relay socket?
	$(PY) scripts/liveness.py

audit: ## Show the last trust-gate decisions (verify the gate is firing; pass N=… to change count)
	$(PY) scripts/audit_tail.py -n $(or $(N),15)

# The preflight is the same binary systemd runs as ExecStartPre, so `doctor` shows
# exactly what service start will see. It prints the resolved hub path, `WARN:` lines for
# durability conditions (no remote / unpushed backlog / dirty hub tree — these exit 0 and
# never block start) and `FAIL:` lines for leak conditions (which do). Both streams are
# left unredirected so the WARN lines surface here too.
doctor: ## Aggregate health check: prereqs, venv, secrets + personal-state layout, liveness
	@echo "== prereqs =="; command -v claude >/dev/null && claude --version || echo "  claude: MISSING (see SETUP step 2)"
	@echo "== venv ==";    test -x $(PY) && echo "  $$($(PY) --version)" || echo "  .venv: MISSING (run: make venv)"
	@echo "== secrets + personal-state layout =="; if $(PY) scripts/secrets_preflight.py; then :; else echo "  secrets-preflight FAILED (exit $$?) — the service will REFUSE TO START until this is fixed; WARN lines above are durability-only and do not block start"; fi
# Reads the stored verdict rather than the journal: the unit re-verifies at every start,
# but on the boot path that output does not reliably reach journald, so the log is not a
# dependable place to confirm it. The cache is written by the probe itself.
	@echo "== hub remote =="; $(PY) scripts/hub_remote.py --cached 2>&1 | sed 's/^/  /' || true
	@echo "== liveness =="; if $(PY) scripts/liveness.py; then :; else echo "  not live (exit $$?) — a traceback above means the probe itself errored, not just idle"; fi

smoke: ## SC0 preflight gate for the smoke test, SC1–SC9 (see docs/SMOKE-TEST.md)
	$(PY) -m scripts.smoke_test

env-url: ## Print the owner-equivalent reconnect deep-link (TTY only — refuses to be redirected)
	$(PY) scripts/env_url.py

# --- interactive (make hosts these; the docs carry the answers to give) -------

auth: ## Interactive Claude.ai subscription login — pick "1. Claude account with subscription"
	claude

# `--spawn=same-dir` is passed for the same reason the unit passes it: it is the mode the
# service runs in, and supplying it here removes an interactive prompt the service never
# sees. That prompt is not harmless — the TUI reads it in raw mode, so a stray Ctrl-C
# arrives as a literal byte instead of SIGINT and the priming step wedges, which is how a
# real install lost it. The "Enable Remote Control?" consent has no flag and still stands.
#
# The banner, QR code and status lines push setup's instructions off screen, so the next
# step is printed again on the way out. Ctrl-C (how the banner says to stop) reaches make
# too, and make abandons the rest of a recipe on it, so the recipe shell catches INT with
# a no-op handler. A handler, not `trap '' INT`: an ignored signal is inherited by claude,
# which would then not stop on Ctrl-C, while a caught one is reset to default on exec.
prime-consent: ## One-time Remote Control consent — answer "y" (the only prompt left)
	@printf '\nAnswer  y  to "Enable Remote Control?". Check the session appears at claude.ai/code,\n'
	@printf 'then stop it with Ctrl-C. The next step is printed when it exits.\n\n'
	@trap 'true' INT; \
	claude remote-control --name $(NAME) --spawn=same-dir --permission-mode auto; \
	printf '\n== Consent done? Next, resume setup (service, then liveness): ==\n\n    make setup\n\n'

# --- dev ----------------------------------------------------------------------

lint: ## [dev] ruff-lint the python sources
	ruff check trust scripts

# Three steps, unattended, stopping at the first failure: install the pinned gitleaks
# (scripts/install-gitleaks.sh holds the only version and SHA-256), install both hook
# types, then run the leak gate once. The framework hides a passing hook's output, so the
# verbose run is the one place a maintainer sees the coverage line: "value rules skipped"
# there means no value list is declared for this clone (git config leakgate.values). The
# hooks find gitleaks on your own PATH later, not this one: keep ~/.local/bin on it, or
# set GITLEAKS.
dev: ## [dev] Install gitleaks + the pre-commit and pre-push hooks (hygiene, ruff, leak gate)
	{ command -v pre-commit >/dev/null || { command -v uv >/dev/null && uv tool install pre-commit; } || pipx install pre-commit; }
	sh scripts/install-gitleaks.sh
	pre-commit install --hook-type pre-commit --hook-type pre-push
	pre-commit run leak-gate --verbose
