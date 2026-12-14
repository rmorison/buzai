"""`install.sh`'s root phase is a contract too, and this holds it to the part hubs need.

A fresh service account has no git committer identity. The hub store is a git repository,
so `make hub-init` refuses to commit without one — and refuses *early*, before moving
anything, which is correct but leaves the documented setup dead-ended: hub-init fails,
personal content stays in the public checkout, and `secrets_preflight` then blocks service
start on exactly that content. Observed end to end on a clean install, which is how it was
found; nothing in the bootstrap or the setup driver had ever set an identity.

Parsing the real script is the same approach `test_service_unit.py` takes with the unit
template, and for the same reason: the artifact is what ships, so the artifact is what is
asserted. The behaviour that needs root (chown) cannot run here, so these tests pin the
properties a reader can verify statically — the guard, the symlink refusal, the ownership
handoff — and the docs are checked for drift alongside.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
HOST_BOOTSTRAP = REPO_ROOT / "docs" / "HOST-BOOTSTRAP.md"


def root_phase() -> str:
    """The body of `root_phase()` — identity work outside it would never run as root."""
    text = INSTALL_SH.read_text()
    start = text.index("root_phase() {")
    end = text.index(
        "\n# ------------------------------------------------------------------ user phase"
    )
    return text[start:end]


class TestTheBootstrapGivesTheAccountAGitIdentity(unittest.TestCase):
    def setUp(self):
        self.phase = root_phase()

    def test_an_identity_is_written_into_the_accounts_gitconfig(self):
        self.assertIn(".gitconfig", self.phase)
        self.assertRegex(self.phase, r"\[user\]")
        self.assertRegex(self.phase, r"name\s*=\s*\$user")
        self.assertRegex(self.phase, r"email\s*=\s*\$user@")

    def test_it_is_skipped_when_one_is_already_set(self):
        # re-running the bootstrap must not append a second [user] section, and must not
        # overwrite an identity the owner chose
        self.assertRegex(self.phase, r"grep -qs .*email.*\$gitconfig")
        self.assertIn("already set in .gitconfig — skipping", self.phase)

    def test_the_target_is_refused_if_it_is_a_symlink(self):
        # every other root-phase write into the account's home does this: the script
        # appends as root, and a symlink would redirect that write out of the home
        self.assertRegex(self.phase, r'refuse_symlink "\$gitconfig"')

    def test_the_file_ends_up_owned_by_the_service_account(self):
        # written as root; left root-owned it would be unreadable to change and wrong
        self.assertRegex(self.phase, r'chown "\$user:\$user" "\$gitconfig"')

    def test_it_runs_before_the_probes_that_can_fail_the_bootstrap(self):
        identity = self.phase.index("$gitconfig")
        probe = self.phase.index("manager probe")
        self.assertLess(identity, probe)


class TestTheInstallerCanFetchARequestedBranch(unittest.TestCase):
    """The user phase could only ever fetch the repo's default branch, so the published
    one-liner — the path every adopter actually takes — was the one path that could not be
    rehearsed before shipping it. A whole fresh-install smoke test had to be run by cloning
    a branch by hand and calling `make setup`, which tests everything except the installer.

    The tarball fallback was worse than unparameterised: it hardcoded `main`, so any fork
    whose default branch is named something else got a working `git clone` and a 404 on the
    fallback — on exactly the hosts that lack git and therefore depend on it.

    Both phases must name the SAME ref. The root phase prints the user-phase command, and
    printing a `main` URL after bootstrapping from a branch would hand the owner an
    installer for different code than the one they just ran.
    """

    def setUp(self):
        self.text = INSTALL_SH.read_text()

    def test_the_ref_defaults_to_main(self):
        self.assertRegex(self.text, r'BUZAI_REF="\$\{BUZAI_REF:-main\}"')

    def test_the_clone_fetches_that_ref(self):
        # both the .git and bare-URL attempts, or the fallback silently ignores the ref
        self.assertEqual(self.text.count('--branch "$BUZAI_REF"'), 2)

    def test_the_tarball_fallback_is_not_pinned_to_main(self):
        self.assertNotIn("archive/refs/heads/main.tar.gz", self.text)
        self.assertIn("archive/refs/heads/$BUZAI_REF.tar.gz", self.text)

    def test_the_printed_next_step_names_the_same_ref(self):
        self.assertNotIn("${BUZAI_REPO}/raw/main/install.sh", self.text)
        self.assertIn("${BUZAI_REPO}/raw/${BUZAI_REF}/install.sh", self.text)

    def test_a_non_default_ref_is_passed_through_to_the_user_phase(self):
        # bootstrapping from a branch must tell the owner to install that same branch
        self.assertIn("BUZAI_REF=${BUZAI_REF} bash", self.text)

    def test_a_default_ref_warns_that_it_cannot_detect_a_branch_bootstrap(self):
        """The dangerous case is the DEFAULT one: bootstrap from a branch URL without
        setting BUZAI_REF, and the printed user-phase command installs main onto an
        account bootstrapped from other code — silently, with no error. curl hands the
        script no URL, so it cannot detect this; it can only say so."""
        self.assertIn("pass BUZAI_REF=<branch> to both phases", self.text)
        # one line, and not phrased as a question aimed at the reader: the adopter
        # following QUICKSTART did not fetch from a branch and should not be asked
        self.assertNotIn("Fetched this script from a branch?", self.text)

    def test_the_variable_is_documented_with_the_others(self):
        self.assertRegex(self.text, r"#\s+BUZAI_REF=<branch>")


class TestConsentStepProbesLikeEveryOtherStep(unittest.TestCase):
    """The driver promises it "probes each step, skips what's already done, pauses only
    where a human is required". Step 7 did not probe: it printed instructions for a
    command needing the very shell its prompt was blocking, then asked "Done (or not
    needed)?" — a question whose only truthful first-pass answer is N.

    The consent dialog records itself account-wide in ~/.claude.json. Measured both ways
    on real installs: absent on a fresh account that genuinely needed priming, true on one
    whose service then registered without it.
    """

    def setUp(self):
        self.text = INSTALL_SH.read_text()

    def test_there_is_a_probe_for_recorded_consent(self):
        self.assertIn("consent_recorded()", self.text)
        self.assertIn("remoteDialogSeen", self.text)

    def consent_step(self) -> str:
        start = self.text.index('step "8/10')
        return self.text[start : self.text.index('step "9/10', start)]

    def test_the_consent_step_uses_it_to_skip(self):
        self.assertIn("if consent_recorded ||", self.consent_step())
        self.assertIn("consent recorded", self.consent_step())

    def test_the_pause_asks_nothing(self):
        # The probe sees the consent on the re-run, so the step is a plain stop. A y/N
        # prompt here could only be answered N on the first pass, which read as
        # "no, don't go ahead" to an owner who meant to go ahead (smoke-test finding).
        step = self.consent_step()
        self.assertNotIn("confirm_or_pause", step)
        self.assertNotIn("answer N", step)
        self.assertIn("pause_exit", step)

    def test_a_by_hand_marker_still_overrides_a_probe_that_misses(self):
        step = self.consent_step()
        self.assertIn("[ -f .buzai/setup-consent-done ]", step)
        self.assertIn("touch $(checkout_display)/.buzai/setup-consent-done", step)

    def test_the_pause_still_names_the_command_and_the_resume(self):
        self.assertIn("make prime-consent", self.text)
        self.assertIn("make setup", self.text)


class TestTheDocsDescribeTheSameStep(unittest.TestCase):
    """Docs drift is how a bootstrap step becomes folklore. Both places are checked."""

    def setUp(self):
        self.doc = HOST_BOOTSTRAP.read_text()

    def test_the_numbered_step_list_mentions_it(self):
        self.assertRegex(self.doc, r"\*\*Sets a default git identity")

    def test_the_manual_path_shows_how_to_do_it_by_hand(self):
        manual = self.doc[self.doc.index("Manual path") :]
        self.assertIn(".gitconfig", manual)

    def test_the_step_numbering_has_no_duplicates(self):
        listed = re.findall(r"^(\d+)\. \*\*", self.doc, re.MULTILINE)
        self.assertEqual(listed, sorted(listed, key=int))
        self.assertEqual(len(listed), len(set(listed)), f"duplicate step numbers: {listed}")


# The section an owner with an old ~/buzai install is sent to.
MIGRATION = "Moving an existing install to ~/buzai-assistant"


class TestTheUserPhaseInstallsIntoBuzaiAssistant(unittest.TestCase):
    """Issue #17. The Remote Control picker labels an environment by its working
    directory's basename, so a deployment at ~/buzai looks the same as a dev checkout of
    the repo. New installs go to ~/buzai-assistant. A host that already has ~/buzai is
    stopped and pointed at the migration section; a second clone beside it would leave
    two checkouts and a unit serving the old one.

    These run the real user phase in a scratch HOME, from a scratch directory that is not
    a checkout. `git` and `make` are stubs that record their calls, and the admin-account
    guard is waived through its own documented opt-out, so it stays intact. Under root
    the script would take its root phase instead, which must never run from a test."""

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("install.sh runs its root phase as root; never from a test")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.home, self.cwd, stubs = tmp / "home", tmp / "cwd", tmp / "stubs"
        for d in (self.home, self.cwd, stubs):
            d.mkdir()
        self.git_log, self.make_log = tmp / "git.log", tmp / "make.log"
        # the stub clone creates its target (the last argument), as a real one would
        self._stub(
            stubs / "git", f'echo "$@" >> "{self.git_log}"; for a; do t="$a"; done; mkdir -p "$t"'
        )
        self._stub(stubs / "make", f'echo "$(pwd) $*" >> "{self.make_log}"')
        self.path = f"{stubs}:/usr/bin:/bin"

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _stub(path: Path, body: str):
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def checkout(self, name: str) -> Path:
        root = self.home / name
        (root / "trust").mkdir(parents=True)
        (root / "Makefile").write_text("")
        return root

    def user_phase(self, **extra: str) -> subprocess.CompletedProcess:
        env = {"HOME": str(self.home), "PATH": self.path, "BUZAI_ALLOW_ADMIN_INSTALL": "1", **extra}
        return subprocess.run(
            ["bash", str(INSTALL_SH)],
            cwd=self.cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def logged(self, log: Path) -> str:
        return log.read_text() if log.exists() else ""

    def test_a_fresh_account_clones_into_buzai_assistant(self):
        run = self.user_phase()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f"{self.home}/buzai-assistant", self.logged(self.git_log))
        self.assertTrue(self.logged(self.make_log).startswith(f"{self.home}/buzai-assistant setup"))

    def test_an_old_buzai_install_is_stopped_and_pointed_at_the_migration(self):
        self.checkout("buzai")
        run = self.user_phase()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(MIGRATION, run.stderr)
        self.assertIn("Nothing was moved", run.stderr)
        self.assertEqual(self.logged(self.git_log), "", "it must not clone beside the old install")
        self.assertEqual(self.logged(self.make_log), "")

    def test_the_keep_it_remedy_is_a_command_that_works(self):
        # `BUZAI_WORKDIR=… curl … | bash` sets the variable for curl, not bash, so a hint
        # phrased as an env var loops the owner straight back into this stop
        old = self.checkout("buzai")
        run = self.user_phase()
        self.assertIn(f"cd {old} && make setup", run.stderr)
        self.assertNotIn("re-run with BUZAI_WORKDIR", run.stderr)

    def test_an_empty_workdir_is_not_a_chosen_location(self):
        # an empty value falls back to the default path, so it must not skip the stop
        self.checkout("buzai")
        run = self.user_phase(BUZAI_WORKDIR="")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(MIGRATION, run.stderr)
        self.assertEqual(self.logged(self.git_log), "")

    def test_an_owner_who_names_the_old_path_keeps_it(self):
        old = self.checkout("buzai")
        run = self.user_phase(BUZAI_WORKDIR=str(old))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.logged(self.git_log), "")
        self.assertTrue(self.logged(self.make_log).startswith(f"{old} setup"))

    def test_an_already_migrated_host_continues_in_buzai_assistant(self):
        self.checkout("buzai")
        new = self.checkout("buzai-assistant")
        run = self.user_phase()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(self.logged(self.make_log).startswith(f"{new} setup"))

    def test_the_documented_default_matches(self):
        documented = "(default: $HOME/buzai-assistant)" in INSTALL_SH.read_text()
        self.assertTrue(documented, "the BUZAI_WORKDIR usage line names another default")


class TestTheCloneRecordsTheDefaultBranch(unittest.TestCase):
    """Issue #41. The user phase clones with `--depth 1 --branch <ref>`, which never sets
    origin/HEAD. Remote Control reads that ref to tag sessions with a branch, and warns
    about missing "default-branch evidence" on every start without it.

    These run the real user phase with real git, cloning from a scratch repository whose
    default branch is main and which also has a branch. Only `make` is a stub."""

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("install.sh runs its root phase as root; never from a test")
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.home, self.cwd, stubs = tmp / "home", tmp / "cwd", tmp / "stubs"
        for d in (self.home, self.cwd, stubs):
            d.mkdir()
        (stubs / "make").write_text("#!/bin/sh\nexit 0\n")
        (stubs / "make").chmod(0o755)
        self.path = f"{stubs}:/usr/bin:/bin"
        self.remote = tmp / "remote"
        self.git("init", "-q", "-b", "main", str(self.remote))
        self.git("-C", str(self.remote), "commit", "-q", "--allow-empty", "-m", "one")
        self.git("-C", str(self.remote), "branch", "some-branch")

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        run = subprocess.run(
            ["git", *identity, *args],
            check=False,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        if run.returncode != 0:
            raise AssertionError(f"git {args}: {run.stderr}")
        return run.stdout.strip()

    def install(self, ref: str) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": self.path,
            "BUZAI_ALLOW_ADMIN_INSTALL": "1",
            "BUZAI_REPO": f"file://{self.remote}",
            "BUZAI_REF": ref,
        }
        return subprocess.run(
            ["bash", str(INSTALL_SH)],
            check=False,
            cwd=self.cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def origin_head(self) -> str:
        workdir = str(self.home / "buzai-assistant")
        try:
            return self.git("-C", workdir, "symbolic-ref", "refs/remotes/origin/HEAD")
        except AssertionError:
            return ""

    def test_a_main_install_records_origin_head(self):
        run = self.install("main")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.origin_head(), "refs/remotes/origin/main")

    def test_a_branch_install_carries_on_without_it(self):
        # the single-branch clone has no origin/main, so `-a` fails; that must not stop
        # the install, and nothing is pointed at a branch that is not the default
        run = self.install("some-branch")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.origin_head(), "")
        self.assertNotIn("Not a valid ref", run.stdout + run.stderr)


def shell_function(name: str) -> str:
    """One function's definition, cut from the install.sh text. Sourcing the script
    would run its entry `case`, so the function is lifted out and run on its own."""
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", INSTALL_SH.read_text(), re.M | re.S)
    if match is None:
        raise AssertionError(f"install.sh defines no {name}()")
    return match.group(0)


class TestSetupNoticesAUnitServingAnotherCheckout(unittest.TestCase):
    """Issue #17. Setup's service step passed whenever a unit file existed. After a move,
    or on a host with two checkouts, that unit can serve a different checkout from the
    one being set up, and setup would report it done. Steps 1-7 need real credentials,
    so the comparison lives in a helper that is run here on its own.

    The unit on disk usually carries the unsubstituted `%h/...` value: `make
    service-install` leaves the template's path alone when the checkout is the default,
    and every legacy unit reads `%h/buzai`. A raw string compare would refuse them all."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.unit = self.home / ".config" / "systemd" / "user" / "claude-remote.service"
        self.unit.parent.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def serves(self, working_directory: str, checkout: str) -> bool:
        self.unit.write_text(f"[Service]\nWorkingDirectory={working_directory}\n")
        here = self.home / checkout
        here.mkdir(exist_ok=True)
        script = shell_function("unit_workdir") + shell_function("unit_serves_this_checkout")
        run = subprocess.run(
            ["bash", "-c", f"{script}\nunit_serves_this_checkout"],
            cwd=here,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        return run.returncode == 0

    def test_the_default_unsubstituted_unit_serves_buzai_assistant(self):
        self.assertTrue(self.serves("%h/buzai-assistant", "buzai-assistant"))

    def test_a_legacy_unit_still_serves_its_buzai_checkout(self):
        # R4: an install that has not migrated keeps passing setup
        self.assertTrue(self.serves("%h/buzai", "buzai"))

    def test_an_absolute_path_to_this_checkout_serves_it(self):
        self.assertTrue(self.serves(str(self.home / "elsewhere"), "elsewhere"))

    def test_a_unit_serving_another_checkout_does_not(self):
        (self.home / "buzai").mkdir()
        self.assertFalse(self.serves("%h/buzai", "buzai-assistant"))

    def test_setup_refuses_with_the_fix_named(self):
        text = INSTALL_SH.read_text()
        step = text[text.index('step "9/10') : text.index('step "10/10')]
        self.assertIn("unit_serves_this_checkout", step)
        self.assertIn("make service-install", step)
        self.assertIn(MIGRATION, step)

    def test_setup_silences_service_installs_reminder(self):
        # issue #45: setup checked the consent at step 7 and starts the service next
        text = INSTALL_SH.read_text()
        step = text[text.index('step "9/10') : text.index('step "10/10')]
        self.assertIn("make service-install FROM_SETUP=1", step)


def say_function() -> str:
    """install.sh's one-line `say()`, which `shell_function` (multi-line bodies) can't cut."""
    match = re.search(r"^say\(\) +\{.*\}$", INSTALL_SH.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError("install.sh defines no say()")
    return match.group(0) + "\n"


def run_lifted(script: str, env: dict[str, str]) -> str:
    """Run lifted install.sh functions in bash; return stdout, failing on a nonzero exit.
    bash is named by its full path, so a test may hand the script a PATH without it."""
    bash = shutil.which("bash")
    assert bash is not None
    run = subprocess.run(
        [bash, "-c", script],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if run.returncode != 0:
        raise AssertionError(f"exit {run.returncode}: {run.stderr}")
    return run.stdout


class TestTheBootstrapInstallsLocallyByDefault(unittest.TestCase):
    """Issue #39. The usual install is on the machine the owner is sitting at. The root
    phase used to copy the admin's authorized_keys by default and then send the owner to
    `ssh buzai@<this-host>` — but those keys are the ones allowed INTO this machine, not
    its own, so that step was refused. Keys are now copied only on request, and the next
    step is always `sudo -u`."""

    def setUp(self):
        self.text = INSTALL_SH.read_text()
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def copy_keys(self, **extra: str) -> str:
        script = (
            say_function()
            + shell_function("refuse_symlink")
            + shell_function("copy_admin_ssh_keys")
            + f'ssh_ready=""\ncopy_admin_ssh_keys buzai "{self.home}"\necho "ready=$ssh_ready"\n'
        )
        # an invoking admin is present, so only the opt-in stands between it and a copy
        env = {"PATH": "/usr/bin:/bin", "SUDO_USER": "someadmin", **extra}
        return run_lifted(script, env)

    def test_the_copy_defaults_to_off(self):
        self.assertIn('"${BUZAI_COPY_SSH_KEYS:-0}" != "1"', self.text)
        self.assertNotIn("BUZAI_COPY_SSH_KEYS:-1", self.text)

    def test_a_default_bootstrap_copies_no_keys(self):
        out = self.copy_keys()
        self.assertIn("ssh key copy: off", out)
        self.assertIn("BUZAI_COPY_SSH_KEYS=1", out)  # it says how to turn it on
        self.assertTrue(out.rstrip().endswith("ready="), out)
        self.assertFalse((self.home / ".ssh").exists())

    def test_anything_but_1_leaves_it_off(self):
        out = self.copy_keys(BUZAI_COPY_SSH_KEYS="0")
        self.assertIn("ssh key copy: off", out)
        self.assertFalse((self.home / ".ssh").exists())

    def test_the_opt_in_copy_lists_what_it_copied(self):
        step = shell_function("copy_admin_ssh_keys")
        self.assertIn('list_ssh_keys "$admin_keys"', step)
        # the safety rails of the old default copy are kept
        self.assertIn('refuse_symlink "$home/.ssh/authorized_keys"', step)
        self.assertIn("grep -qxF", step)
        self.assertIn('chmod 600 "$home/.ssh/authorized_keys"', step)
        self.assertIn("point-in-time snapshot", step)

    def test_the_admin_refusal_leads_with_sudo(self):
        refusal = shell_function("refuse_admin_account")
        self.assertLess(refusal.index("sudo -u ${BUZAI_USER} -i"), refusal.index("ssh "))

    def test_no_message_sends_the_owner_to_ssh_from_a_workstation(self):
        self.assertNotIn("from your workstation", self.text)


class TestCopiedKeysAreListedByFingerprint(unittest.TestCase):
    """With BUZAI_COPY_SSH_KEYS=1 the copy takes every key that can log in as the admin,
    stale ones included, into the account that holds the owner's hubs and credentials.
    The owner has to be able to see which keys those are."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def listed(self, keys: Path, path: str) -> str:
        script = say_function() + shell_function("list_ssh_keys") + f'list_ssh_keys "{keys}"\n'
        return run_lifted(script, {"PATH": path})

    def test_each_key_shows_its_fingerprint_and_comment(self):
        if shutil.which("ssh-keygen") is None:
            self.skipTest("ssh-keygen not installed")
        lines = []
        for comment in ("laptop key", "old phone"):
            key = self.tmp / comment.replace(" ", "-")
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(key)],
                check=True,
            )
            lines.append(key.with_suffix(".pub").read_text().strip())
        keys = self.tmp / "authorized_keys"
        keys.write_text(f"{lines[0]}\n# a comment\nnot a key\nno-pty {lines[1]}\n")
        out = self.listed(keys, "/usr/bin:/bin")
        rows = [row for row in out.splitlines() if row.strip()]
        self.assertEqual(len(rows), 2, out)
        self.assertRegex(rows[0], r"SHA256:\S+ laptop key")
        self.assertRegex(rows[1], r"SHA256:\S+ old phone")

    def test_without_ssh_keygen_it_says_so(self):
        # a PATH holding only sed, so `command -v ssh-keygen` finds nothing
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        sed = shutil.which("sed")
        assert sed is not None
        (bin_dir / "sed").symlink_to(sed)
        keys = self.tmp / "authorized_keys"
        keys.write_text("ssh-ed25519 AAAA test\n")
        out = self.listed(keys, str(bin_dir))
        self.assertIn("couldn't list fingerprints", out)
        self.assertIn(str(keys), out)


class TestTheClosingMessageSwitchesInWithSudo(unittest.TestCase):
    def closing(self, ssh_ready: str, ref: str = "main") -> str:
        script = (
            say_function()
            + shell_function("print_next_steps")
            + f'print_next_steps buzai "{ssh_ready}"\n'
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "BUZAI_REF": ref,
            "BUZAI_REPO": "https://example.invalid/buzai",
        }
        return run_lifted(script, env)

    def test_the_next_step_is_sudo_u_when_no_keys_were_copied(self):
        out = self.closing("")
        self.assertIn("sudo -u buzai -i", out)
        self.assertNotIn("ssh buzai@", out)
        # and it points a remote installer at the opt-in
        self.assertIn("BUZAI_COPY_SSH_KEYS=1", out)

    def test_the_next_step_is_still_sudo_u_when_keys_were_copied(self):
        out = self.closing("1")
        self.assertIn("sudo -u buzai -i", out)
        self.assertIn("ssh buzai@<this-host>", out)
        self.assertLess(out.index("sudo -u buzai -i"), out.index("ssh buzai@"))
        self.assertIn("Optional", out)

    def test_the_user_phase_line_follows_the_switch(self):
        out = self.closing("")
        self.assertLess(out.index("sudo -u buzai -i"), out.index("install.sh | bash"))

    def test_a_branch_bootstrap_still_passes_its_ref_on(self):
        out = self.closing("", ref="some-branch")
        self.assertIn("raw/some-branch/install.sh | BUZAI_REF=some-branch bash", out)

    # Issue #41: the fallback clone line ignored BUZAI_REF, so following it on a branch
    # bootstrap installed main.
    def test_a_branch_bootstraps_fallback_clone_names_the_branch(self):
        out = self.closing("", ref="some-branch")
        self.assertIn(
            "(or: git clone --branch some-branch https://example.invalid/buzai.git "
            "~/buzai-assistant && cd ~/buzai-assistant && make setup)",
            out,
        )

    def test_a_main_bootstraps_fallback_clone_is_unchanged(self):
        out = self.closing("")
        self.assertIn(
            "(or: git clone https://example.invalid/buzai.git "
            "~/buzai-assistant && cd ~/buzai-assistant && make setup)",
            out,
        )
        self.assertNotIn("--branch", out)


class TestTheDocsLeadWithTheLocalInstall(unittest.TestCase):
    """Remote install and service-account ssh live in one optional HOST-BOOTSTRAP section;
    the other docs lead with `sudo -u` and link there."""

    REMOTE_HEADING = "## Installing on a remote host"
    REMOTE_LINK = "HOST-BOOTSTRAP.md#installing-on-a-remote-host"

    def remote_section(self) -> str:
        doc = HOST_BOOTSTRAP.read_text()
        start = doc.index(self.REMOTE_HEADING)
        end = doc.find("\n## ", start + 1)
        return doc[start : end if end != -1 else len(doc)]

    def test_the_remote_section_carries_the_opt_in_and_the_caveat(self):
        section = self.remote_section()
        self.assertIn("BUZAI_COPY_SSH_KEYS=1", section)
        self.assertIn("data-center", section)
        self.assertIn("pam_systemd", section)
        self.assertIn("point-in-time snapshot", section)

    def test_quickstart_and_setup_switch_in_with_sudo_and_link_the_remote_section(self):
        for name in ("QUICKSTART.md", "SETUP.md"):
            doc = (REPO_ROOT / "docs" / name).read_text()
            self.assertIn("sudo -u buzai -i", doc, name)
            self.assertIn(self.REMOTE_LINK, doc, name)
            self.assertNotIn("BUZAI_COPY_SSH_KEYS=0", doc, name)
            self.assertNotIn("from your workstation", doc, name)

    def test_host_bootstrap_has_no_opt_out_instruction_left(self):
        self.assertNotIn("BUZAI_COPY_SSH_KEYS=0", HOST_BOOTSTRAP.read_text())


def fail_function() -> str:
    """install.sh's one-line `fail()`, cut the same way as `say_function`."""
    match = re.search(r"^fail\(\) +\{.*\}$", INSTALL_SH.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError("install.sh defines no fail()")
    return match.group(0) + "\n"


class TestSetupRunsTheTestSuiteQuietly(unittest.TestCase):
    """Issue #47. Setup's step 5 ran `make test` with its full output, and several tests
    print FAIL and boom on purpose. Both suites ended OK, but an owner reading the setup
    transcript saw FAIL and concluded the install was broken. Setup now prints one line
    when the suite passes and everything when it does not. The suite is a stub here: a
    shell function standing in for `make test`, handed to the runner as its command."""

    PASSING = (
        "suite() {\n"
        "  echo 'trust-check FAIL: gate self-test failed:' >&2; echo boom >&2\n"
        "  printf 'Ran 98 tests in 0.1s\\n\\nOK\\n'\n"
        "  echo 'Traceback (most recent call last):' >&2\n"
        "  printf 'Ran 911 tests in 23.4s\\n\\nOK\\n'\n"
        "}\n"
    )
    FAILING = (
        "suite() {\n"
        "  printf 'Ran 98 tests in 0.1s\\n\\nOK\\n'\n"
        "  echo 'FAIL: test_something (scripts.tests.test_x)' >&2\n"
        "  echo 'AssertionError: 1 != 2' >&2\n"
        "  return 2\n"
        "}\n"
    )

    def run_step(self, suite: str) -> subprocess.CompletedProcess:
        script = (
            say_function()
            + fail_function()
            + shell_function("run_tests_quietly")
            + suite
            + "run_tests_quietly suite\necho after\n"
        )
        return subprocess.run(
            ["bash", "-c", script],
            check=False,
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_a_passing_suite_prints_one_line_with_both_counts(self):
        run = self.run_step(self.PASSING)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, "   ok — 98 + 911 tests passed\nafter\n")
        self.assertEqual(run.stderr, "")

    def test_a_failing_suite_shows_everything_and_stops_setup(self):
        run = self.run_step(self.FAILING)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Ran 98 tests", run.stdout)
        self.assertIn("FAIL: test_something", run.stdout)
        self.assertIn("AssertionError: 1 != 2", run.stdout)
        self.assertIn("setup stopped", run.stderr)
        self.assertNotIn("after", run.stdout)

    def test_step_six_uses_it_and_make_test_stays_verbose(self):
        text = INSTALL_SH.read_text()
        step = text[text.index('step "6/10') : text.index('step "7/10')]
        self.assertIn("run_tests_quietly make test", step)
        makefile = (REPO_ROOT / "Makefile").read_text()
        recipe = makefile[makefile.index("\ntest:") : makefile.index("\ntrust-install:")]
        self.assertNotIn(">/dev/null", recipe)
        self.assertNotIn("-q", recipe)


if __name__ == "__main__":
    unittest.main()


class TestPausesNameTheCheckout(unittest.TestCase):
    """The one-liner leaves the owner's shell outside the checkout, so a pause that
    prints a bare `make auth` fails with "No rule to make target" (found on a smoke-test
    install). Every pause must say where to run it."""

    def pause(self, home: str, pwd: str) -> str:
        script = (
            shell_function("checkout_display")
            + shell_function("pause_exit")
            + f'cd "{pwd}" && pause_exit "Log in once:  make auth"\n'
        )
        return run_lifted(script, {"PATH": "/usr/bin:/bin", "HOME": home})

    def test_a_pause_names_the_checkout_under_home_with_a_tilde(self):
        with tempfile.TemporaryDirectory() as home:
            checkout = Path(home, "buzai-assistant")
            checkout.mkdir()
            out = self.pause(home, str(checkout))
        self.assertIn("make auth", out)
        # the resume step is a command block: cd on its own line, then make setup
        self.assertIn("    cd ~/buzai-assistant\n    make setup\n", out)

    def test_a_checkout_outside_home_is_named_in_full(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
            out = self.pause(home, other)
        self.assertIn(f"    cd {other}\n    make setup\n", out)

    def test_every_pause_puts_cd_before_its_first_make_command(self):
        """The auth and consent pauses name commands of their own; each block must
        start with the cd, not leave it to a note after the block."""
        text = INSTALL_SH.read_text()
        for first in ("    make auth\n", "    make prime-consent\n"):
            at = text.index(first)
            self.assertIn("cd $(checkout_display)", text[at - 80 : at], first)


def one_line_function(name: str) -> str:
    """A one-line install.sh function such as `fail()`, which `shell_function` can't cut."""
    match = re.search(rf"^{name}\(\) +\{{.*\}}$", INSTALL_SH.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError(f"install.sh defines no {name}()")
    return match.group(0) + "\n"


def lifted(*names: str) -> str:
    """`say`, `fail` and the named install.sh functions, ready to run."""
    helpers = one_line_function("say") + one_line_function("fail")
    return helpers + "".join(shell_function(n) for n in names)


def run_bash(
    script: str, env: dict[str, str], *, no_tty: bool = False
) -> subprocess.CompletedProcess:
    """Run a lifted script and return the result, whatever the exit. `no_tty` starts it in
    a new session, which has no controlling terminal, so /dev/tty cannot be opened."""
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, "-c", script],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=no_tty,
    )


# Stand-ins for every command the uninstall would run against the real system. Each
# records its call in $LOG, so a test can assert on what was run and in what order.
# `pgrep` reports processes while $PROCS_LEFT (a counter file) is above zero, and each
# SIGTERM/SIGKILL that "lands" is modelled by $TERM_WORKS / $KILL_WORKS.
UNINSTALL_STUBS = r"""
log() { printf '%s\n' "$*" >>"$LOG"; }
as_account() { log "as_account $*"; }
loginctl() { log "loginctl $*"; }
userdel() { log "userdel $*"; }
sleep() { :; }
procs() { cat "$PROCS_LEFT"; }
pgrep() { log "pgrep $*"; [ "$(procs)" -gt 0 ] && { echo $(($(procs) - 1)) >"$PROCS_LEFT"; return 0; }; return 1; }
pkill() {
  log "pkill $*"
  case "$1" in
    -TERM) [ "${TERM_WORKS:-1}" = 1 ] && echo 0 >"$PROCS_LEFT" ;;
    -KILL) [ "${KILL_WORKS:-1}" = 1 ] && echo 0 >"$PROCS_LEFT" ;;
  esac
  return 0
}
"""


class TestUninstallWaitsForTheAccountsProcesses(unittest.TestCase):
    """Issue #48. By hand, `userdel -r` refused because the account's processes had not
    exited yet (pkill signals, it does not wait); `pkill -w` does not exist everywhere; and
    an open `sudo -u buzai -i` shell ignores SIGTERM, so an unbounded wait loop hung with
    no output. The stop sequence waits by polling, and every wait is bounded."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.log, self.procs = tmp / "log", tmp / "procs"
        self.env = {"PATH": "/usr/bin:/bin", "LOG": str(self.log), "PROCS_LEFT": str(self.procs)}

    def tearDown(self):
        self._tmp.cleanup()

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def pgrep_polls(self) -> int:
        return sum(1 for c in self.calls() if c.startswith("pgrep"))

    def wait(self, still_running: int, seconds: int) -> int:
        """Run `wait_for_no_processes` while pgrep finds processes for `still_running` polls."""
        self.procs.write_text(f"{still_running}\n")
        script = lifted("wait_for_no_processes") + UNINSTALL_STUBS
        script += f"wait_for_no_processes buzai {seconds}\n"
        return run_bash(script, self.env).returncode

    def stop(self, *, term_works: bool, kill_works: bool = True) -> subprocess.CompletedProcess:
        self.procs.write_text("1000\n")  # processes until a signal "lands"
        env = {**self.env, "TERM_WORKS": str(int(term_works)), "KILL_WORKS": str(int(kill_works))}
        script = lifted("wait_for_no_processes", "stop_account") + UNINSTALL_STUBS
        script += "stop_account buzai 999999\necho stopped\n"
        return run_bash(script, env)

    def test_the_wait_returns_once_nothing_is_left(self):
        self.assertEqual(self.wait(still_running=3, seconds=5), 0)
        self.assertEqual(self.pgrep_polls(), 4)

    def test_the_wait_is_bounded(self):
        self.assertNotEqual(self.wait(still_running=1000, seconds=5), 0)
        self.assertLessEqual(self.pgrep_polls(), 7)

    def test_sigterm_that_works_needs_no_sigkill(self):
        run = self.stop(term_works=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("pkill -TERM -u buzai", self.calls())
        self.assertNotIn("pkill -KILL -u buzai", self.calls())
        self.assertIn("processes: none left", run.stdout)

    def test_a_shell_that_ignores_sigterm_gets_sigkill(self):
        run = self.stop(term_works=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        calls = self.calls()
        self.assertLess(calls.index("pkill -TERM -u buzai"), calls.index("pkill -KILL -u buzai"))
        self.assertIn("sending SIGKILL", run.stdout)
        self.assertIn("stopped", run.stdout)

    def test_processes_that_never_clear_stop_it_with_a_clear_error(self):
        run = self.stop(term_works=False, kill_works=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("still running after SIGKILL", run.stderr)
        self.assertIn("nothing was removed", run.stderr)
        self.assertNotIn("stopped", run.stdout)

    def test_linger_and_sessions_go_before_the_signals(self):
        self.stop(term_works=True)
        calls = self.calls()
        term = calls.index("pkill -TERM -u buzai")
        self.assertLess(calls.index("loginctl disable-linger buzai"), term)
        self.assertLess(calls.index("loginctl terminate-user buzai"), term)


class TestUninstallChecksTheHubStore(unittest.TestCase):
    """Issue #48. Removing the account deletes a hub store kept in its home. The uninstall
    refuses while the store holds work its remote does not have, unless told to discard it.

    These run the real check: the hub location comes from `scripts/hub_paths.py` and the
    durability readers from `scripts/secrets_preflight.py`, through this checkout's venv,
    found the way the uninstall finds it — from the unit's WorkingDirectory. Only the
    switch into the account is a stand-in, since it needs root."""

    def setUp(self):
        if not (REPO_ROOT / ".venv" / "bin" / "python").exists():
            self.skipTest("no .venv in this checkout (make venv)")
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
        subprocess.run(
            ["git", *identity, *args],
            check=True,
            capture_output=True,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            timeout=30,
        )

    def unit(self, *, workdir: Path = REPO_ROOT, hubs: str | None = None) -> None:
        unit = self.home / ".config" / "systemd" / "user" / "claude-remote.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        lines = ["[Service]", f"WorkingDirectory={workdir}"]
        if hubs is not None:
            lines.append(f"Environment=BUZAI_HUBS_DIR={hubs}")
        unit.write_text("\n".join(lines) + "\n")

    def hub(self, where: Path) -> Path:
        self.git("init", "-q", "-b", "main", str(where))
        (where / "people.md").write_text("# People\n")
        self.git("-C", str(where), "add", "-A")
        self.git("-C", str(where), "commit", "-q", "-m", "seed")
        return where

    def with_remote(self, hub: Path) -> None:
        remote = self.tmp / "remote.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("-C", str(hub), "remote", "add", "origin", str(remote))
        self.git("-C", str(hub), "push", "-q", "origin", "main")

    def check(self) -> subprocess.CompletedProcess:
        script = lifted("unit_workdir", "hub_unpushed_check")
        script += 'as_account() { shift; "$@"; }\n'
        script += f'hub_unpushed_check buzai "{self.home}"\n'
        return run_bash(script, {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"})

    def test_no_hub_store_is_nothing_to_lose(self):
        self.unit()
        run = self.check()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f"hub store: {self.home}/hubs", run.stdout)

    def test_a_store_with_no_remote_is_refused(self):
        self.unit()
        self.hub(self.home / "hubs")
        run = self.check()
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn("NO remote configured", run.stdout)

    def test_a_fully_pushed_store_passes(self):
        self.unit()
        self.with_remote(self.hub(self.home / "hubs"))
        run = self.check()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_a_commit_not_on_the_remote_is_refused(self):
        self.unit()
        hub = self.hub(self.home / "hubs")
        self.with_remote(hub)
        (hub / "people.md").write_text("# People\n- someone\n")
        self.git("-C", str(hub), "commit", "-q", "-am", "local only")
        run = self.check()
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn("1 commit(s)", run.stdout)
        self.assertIn("make hub-push", run.stdout)

    def test_uncommitted_hub_content_is_refused(self):
        self.unit()
        hub = self.hub(self.home / "hubs")
        self.with_remote(hub)
        (hub / "new.md").write_text("# New\n")
        run = self.check()
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn("uncommitted", run.stdout)

    def test_the_units_hub_override_is_the_store_checked(self):
        # the override belongs in the unit, so that is where the uninstall reads it
        elsewhere = self.hub(self.home / "notes")
        self.unit(hubs="%h/notes")
        run = self.check()
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn(f"hub store: {elsewhere} (from BUZAI_HUBS_DIR)", run.stdout)

    def test_without_a_checkout_to_ask_an_existing_store_cannot_be_checked(self):
        self.unit(workdir=self.home / "buzai-assistant")
        (self.home / "hubs").mkdir()
        run = self.check()
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn("cannot check it", run.stdout)

    def verdict(self, rc: int, **extra: str) -> subprocess.CompletedProcess:
        script = lifted("hub_check_allows_removal") + f"hub_check_allows_removal buzai {rc}\n"
        return run_bash(script, {"PATH": "/usr/bin:/bin", **extra})

    def test_unpushed_work_stops_the_uninstall(self):
        run = self.verdict(3)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("not on its remote", run.stderr)
        self.assertIn("nothing was removed", run.stderr)
        self.assertIn("make hub-push", run.stderr)
        self.assertIn("BUZAI_UNINSTALL_DISCARD_HUBS=1", run.stderr)

    def test_a_store_that_could_not_be_checked_stops_it_too(self):
        run = self.verdict(2)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("could not be checked", run.stderr)

    def test_the_override_lets_it_proceed_and_says_so(self):
        for rc in (2, 3):
            run = self.verdict(rc, BUZAI_UNINSTALL_DISCARD_HUBS="1")
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("removing anyway", run.stdout)

    def test_a_clean_store_passes_quietly(self):
        run = self.verdict(0)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, "")


class TestUninstallAsksFirst(unittest.TestCase):
    """The script usually arrives on a pipe, so it cannot read an answer from stdin. With
    no terminal and no BUZAI_UNINSTALL_YES=1, nobody can confirm, so it refuses."""

    def confirm(self, **extra: str) -> subprocess.CompletedProcess:
        script = lifted("confirm_uninstall") + "confirm_uninstall buzai /home/buzai\necho go\n"
        return run_bash(script, {"PATH": "/usr/bin:/bin", **extra}, no_tty=True)

    def test_it_names_what_it_removes(self):
        out = self.confirm(BUZAI_UNINSTALL_YES="1").stdout
        self.assertIn("removes the account 'buzai'", out)
        self.assertIn("/home/buzai", out)
        self.assertIn("claude-remote", out)
        self.assertIn("linger", out)
        self.assertIn("Nothing is removed from any remote", out)

    def test_with_no_terminal_and_no_yes_it_refuses(self):
        run = self.confirm()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("no terminal to confirm on", run.stderr)
        self.assertIn("BUZAI_UNINSTALL_YES=1", run.stderr)
        self.assertNotIn("go", run.stdout)

    def test_yes_skips_the_question(self):
        run = self.confirm(BUZAI_UNINSTALL_YES="1")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.endswith("go\n"))


class TestUninstallRefusesTheWrongAccount(unittest.TestCase):
    """A home removal cannot be undone, and BUZAI_USER is one typo from the owner's own
    account. `id` is a stand-in reporting the account's uid and groups; the home is a
    scratch directory, marked as a buzai install unless a test says otherwise."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".profile").write_text(
            "\n# wire the per-user systemd bus for `systemctl --user`\n"
            "export XDG_RUNTIME_DIR=/run/user/$(id -u)\n"
        )

    def tearDown(self):
        self._tmp.cleanup()

    def refuses(self, uid: str, groups: str, **extra: str) -> subprocess.CompletedProcess:
        stub = f'id() {{ case "$1" in -u) echo {uid} ;; -nG) echo "{groups}" ;; esac; }}\n'
        script = (
            lifted("uninstall_refuses_account")
            + stub
            + f'uninstall_refuses_account buzai "{self.home}"\n'
        )
        return run_bash(script, {"PATH": "/usr/bin:/bin", **extra})

    def test_a_service_account_is_accepted(self):
        self.assertEqual(self.refuses("1001", "buzai").returncode, 0)

    def test_root_is_refused(self):
        self.assertIn("is root", self.refuses("0", "root").stderr)

    def test_a_system_account_is_refused(self):
        self.assertIn("system account", self.refuses("998", "nogroup").stderr)

    def test_the_invoking_admin_is_refused(self):
        run = self.refuses("1000", "buzai", SUDO_USER="buzai")
        self.assertIn("running this uninstall", run.stderr)

    def test_an_admin_group_member_is_refused(self):
        run = self.refuses("1000", "buzai adm sudo")
        self.assertIn("admin group", run.stderr)

    def test_an_account_buzai_never_set_up_is_refused(self):
        (self.home / ".profile").write_text("export PATH=$HOME/bin:$PATH\n")
        run = self.refuses("1002", "alice")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("no sign of a buzai install", run.stderr)

    def test_a_checkout_or_unit_alone_marks_an_install(self):
        (self.home / ".profile").write_text("")
        (self.home / "buzai-assistant").mkdir()
        (self.home / "buzai-assistant" / "install.sh").write_text("")
        self.assertEqual(self.refuses("1001", "buzai").returncode, 0)


class TestUninstallRunsInOrder(unittest.TestCase):
    """The whole phase with every system command stood in for: what runs, and that a
    refusal stops it before anything is touched. The account name and uid are ones no
    host has, so the real linger and runtime-dir checks find nothing of theirs."""

    USER = "svc-uninstall-test"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.home = tmp / "home"
        self.home.mkdir()
        self.log, self.procs, self.gone = tmp / "log", tmp / "procs", tmp / "gone"
        self.procs.write_text("0\n")

    def tearDown(self):
        self._tmp.cleanup()

    def uninstall(self, hub_rc: int, **extra: str) -> subprocess.CompletedProcess:
        # getent knows the account until userdel runs; userdel removes the home
        stubs = UNINSTALL_STUBS + (
            'id() { case "$1" in -u) echo 999999 ;; -nG) echo "$2" ;; esac; }\n'
            f'getent() {{ [ "$1" = passwd ] && [ ! -e "{self.gone}" ] '
            f'&& echo "$2:x:999999:999999::{self.home}:/bin/bash"; }}\n'
            f'hub_unpushed_check() {{ log "hub_unpushed_check $*"; return {hub_rc}; }}\n'
            f'userdel() {{ log "userdel $*"; rm -rf "{self.home}"; touch "{self.gone}"; }}\n'
        )
        script = (
            lifted(
                "hub_check_allows_removal",
                "confirm_uninstall",
                "wait_for_no_processes",
                "stop_account",
                "verify_removed",
                "uninstall_phase",
            )
            + stubs
            + f"uninstall_phase {self.USER}\n"
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "LOG": str(self.log),
            "PROCS_LEFT": str(self.procs),
            "BUZAI_UNINSTALL_YES": "1",
            **extra,
        }
        return run_bash(script, env, no_tty=True)

    def calls(self) -> list[str]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [" ".join(line.split()[:2]) for line in lines]

    def test_a_clean_install_is_removed_and_verified(self):
        run = self.uninstall(0)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        calls = self.calls()
        self.assertLess(
            calls.index("hub_unpushed_check " + self.USER), calls.index("loginctl disable-linger")
        )
        self.assertLess(calls.index("pkill -TERM"), calls.index("userdel -r"))
        self.assertIn("verified: no account, group, home, linger or runtime dir", run.stdout)
        self.assertIn("claude.ai/code until you remove them there", run.stdout)
        self.assertFalse(self.home.exists())

    def test_unpushed_hub_work_stops_it_before_anything_is_touched(self):
        run = self.uninstall(3)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.calls(), ["hub_unpushed_check " + self.USER])
        self.assertTrue(self.home.exists())

    def test_with_no_terminal_and_no_yes_nothing_is_touched(self):
        run = self.uninstall(0, BUZAI_UNINSTALL_YES="")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.calls(), ["hub_unpushed_check " + self.USER])
        self.assertTrue(self.home.exists())

    def test_what_is_left_behind_is_named(self):
        script = (
            lifted("verify_removed")
            + "getent() { return 2; }\nsleep() { :; }\n"
            + f'verify_removed {self.USER} 999999 "{self.home}"\n'
        )
        run = run_bash(script, {"PATH": "/usr/bin:/bin"})
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(f"the home {self.home}", run.stderr)

    def test_the_entry_point_needs_root_and_make_uses_one_sudo(self):
        text = INSTALL_SH.read_text()
        entry = text[text.index("  --uninstall)") :]
        entry = entry[: entry.index(";;")]
        self.assertIn('[ "$(id -u)" -eq 0 ]', entry)
        self.assertIn("sudo bash -s -- --uninstall", entry)
        makefile = (REPO_ROOT / "Makefile").read_text()
        recipe = makefile[makefile.index("\nuninstall:") : makefile.index("\nsetup:")]
        self.assertEqual(recipe.count("sudo "), 1, recipe)
        self.assertIn("install.sh --uninstall", recipe)


class TestTheDocsSayHowToRemoveAnInstall(unittest.TestCase):
    def section(self) -> str:
        doc = HOST_BOOTSTRAP.read_text()
        start = doc.index("## Removing an install")
        end = doc.find("\n## ", start + 1)
        return doc[start : end if end != -1 else len(doc)]

    def test_it_gives_both_commands_and_the_overrides(self):
        section = self.section()
        self.assertIn("sudo bash -s -- --uninstall", section)
        self.assertIn("make uninstall", section)
        self.assertIn("BUZAI_UNINSTALL_YES=1", section)
        self.assertIn("BUZAI_UNINSTALL_DISCARD_HUBS=1", section)

    def test_it_says_remote_control_environments_stay_listed(self):
        self.assertIn("claude.ai/code", self.section())
