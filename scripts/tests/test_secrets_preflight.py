import io
import json
import os
import secrets
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.hub_commit import Backlog
from scripts.hub_init import initialize
from scripts.hub_remote import GitResult
from scripts.hub_remote import default_git_runner as real_git
from scripts.secrets_preflight import (
    REMOTE_GRACE_SECONDS,
    Findings,
    HubState,
    HubTarget,
    _git_tracked,
    _repo_secret_candidates,
    account_credential_violations,
    assess,
    backlog_warning,
    credential_warning,
    dirty_warning,
    enclosing_repo,
    env_file_problems,
    extra_header_problems,
    header_scope_match,
    fatal_problems,
    hub_checkout_problems,
    hub_content_problems,
    inspect_hub,
    main,
    nested_repo_warning,
    notes_for,
    origin_credential_violations,
    perm_problems,
    read_credentials,
    problems,
    read_marker,
    report,
    resolve_hub_target,
    stale_remote_warning,
    tracked_problems,
    warnings_for,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)

# Hermetic git: a maintainer's global credential.helper / gpgsign / defaultBranch must
# not leak into these tests, and a machine with no git config at all must pass.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "buzai tests",
    "GIT_AUTHOR_EMAIL": "tests@example.invalid",
    "GIT_COMMITTER_NAME": "buzai tests",
    "GIT_COMMITTER_EMAIL": "tests@example.invalid",
}
_SAVED: dict[str, str | None] = {}


def setUpModule():
    for key, value in GIT_ENV.items():
        _SAVED[key] = os.environ.get(key)
        os.environ[key] = value


def tearDownModule():
    for key, value in _SAVED.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def git(*args) -> None:
    subprocess.run(["git", *args], capture_output=True, text=True, check=True)


def make_repo(path: Path) -> Path:
    """A real, local, network-free git repo — no test here ever leaves the box."""
    path.mkdir(parents=True, exist_ok=True)
    git("-C", str(path), "init", "-q", "-b", "main")
    return path


def commit_all(path: Path, message: str = "seed") -> None:
    git("-C", str(path), "add", "-A")
    git("-C", str(path), "commit", "-q", "-m", message)


class TestSecretsPreflight(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _mk(self, name, mode):
        p = self.dir / name
        p.write_text("SECRET=x")
        os.chmod(p, mode)
        return p

    def test_0600_passes(self):
        p = self._mk("email.env", 0o600)
        self.assertEqual(perm_problems([p]), [])

    def test_0644_fails(self):
        p = self._mk("email.env", 0o644)
        probs = perm_problems([p])
        self.assertEqual(len(probs), 1)
        self.assertIn("must be 0600", probs[0])

    def test_creds_0644_fails(self):
        p = self._mk(".credentials.json", 0o640)
        self.assertEqual(len(perm_problems([p])), 1)

    def test_missing_file_skipped(self):
        self.assertEqual(perm_problems([self.dir / "nope.env"]), [])

    def test_owner_exec_bit_fails(self):
        # 0o700 has no group/other access but still diverges from 0600 (exec bit)
        p = self._mk("email.env", 0o700)
        probs = perm_problems([p])
        self.assertEqual(len(probs), 1)
        self.assertIn("must be 0600", probs[0])

    def test_tracked_secret_fails(self):
        probs = tracked_problems(["deploy/env/email.env"], is_tracked=lambda p: True)
        self.assertEqual(len(probs), 1)
        self.assertIn("tracked by git", probs[0])

    def test_untracked_secret_passes(self):
        self.assertEqual(tracked_problems(["deploy/env/email.env"], is_tracked=lambda p: False), [])

    # --- managed-connector-only: zero local secrets is valid (not a failure) ---

    def test_no_local_secrets_is_ok_when_creds_clean(self):
        # managed-only adopter: no local *.env files; credentials.json at 0600 → no problems
        creds = self._mk(".credentials.json", 0o600)
        self.assertEqual(problems([], [], creds, is_tracked=lambda p: False), [])

    def test_no_local_secrets_still_checks_creds_perms(self):
        # even with zero local secrets, loose credentials.json perms must still fail
        creds = self._mk(".credentials.json", 0o644)
        probs = problems([], [], creds, is_tracked=lambda p: False)
        self.assertEqual(len(probs), 1)
        self.assertIn("must be 0600", probs[0])

    def test_problems_flags_tracked_repo_secret(self):
        creds = self._mk(".credentials.json", 0o600)
        probs = problems([], ["deploy/env/email.env"], creds, is_tracked=lambda p: True)
        self.assertTrue(any("tracked by git" in p for p in probs))


# --- characterization: the pre-U6 contract, pinned ---------------------------------
#
# This script is the systemd `ExecStartPre`, so a regression here does not fail a test
# in CI, it keeps the service off the air, retrying every minute, until someone fixes
# it. These tests pin the exact behavior the perms/tracked checks had BEFORE the
# structural checks were added, so extending the script cannot quietly change what it
# already refused.


class TestPermProblemsCharacterization(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _mk(self, name, mode):
        p = self.dir / name
        p.write_text("SECRET=x")
        os.chmod(p, mode)
        return p

    def test_message_format_is_path_octal_mode(self):
        p = self._mk("email.env", 0o644)
        self.assertEqual(perm_problems([p]), [f"{p} is 0o644, must be 0600"])

    def test_0400_passes(self):
        # read-only-for-owner is stricter than 0600 and has always been accepted
        self.assertEqual(perm_problems([self._mk("email.env", 0o400)]), [])

    def test_group_only_bit_fails(self):
        # 0o060: no owner bits at all, but group can read — still a leak
        self.assertEqual(len(perm_problems([self._mk("email.env", 0o060)])), 1)

    def test_accepts_str_paths(self):
        p = self._mk("email.env", 0o644)
        self.assertEqual(len(perm_problems([str(p)])), 1)

    def test_reports_every_offender_in_input_order(self):
        a = self._mk("a.env", 0o644)
        b = self._mk("b.env", 0o666)
        self.assertEqual([q.split()[0] for q in perm_problems([a, b])], [str(a), str(b)])

    def test_directory_is_not_special_cased(self):
        # a 0700 directory reports, exactly as it did before: this check has never
        # distinguished files from directories, and callers only ever feed it files
        (self.dir / "sub").mkdir(mode=0o700)
        self.assertEqual(len(perm_problems([self.dir / "sub"])), 1)


class TestTrackedProblemsCharacterization(unittest.TestCase):
    def test_message_format(self):
        self.assertEqual(
            tracked_problems(["x.env"], is_tracked=lambda p: True),
            ["x.env is tracked by git (secrets must be untracked)"],
        )

    def test_is_tracked_receives_each_path_unchanged(self):
        seen = []
        tracked_problems(["a.env", Path("b.env")], is_tracked=lambda p: seen.append(p) or False)
        self.assertEqual(seen, ["a.env", Path("b.env")])

    def test_empty_input_is_clean(self):
        self.assertEqual(tracked_problems([], is_tracked=lambda p: True), [])


class TestProblemsCharacterization(unittest.TestCase):
    """`problems()` composition: perms over secrets+repo-secrets+creds, then tracked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _mk(self, name, mode):
        p = self.dir / name
        p.write_text("SECRET=x")
        os.chmod(p, mode)
        return p

    def test_perm_problems_come_before_tracked_problems(self):
        loose = self._mk("email.env", 0o644)
        creds = self._mk(".credentials.json", 0o600)
        probs = problems([loose], [], creds, is_tracked=lambda p: True)
        self.assertEqual(len(probs), 2)
        self.assertIn("must be 0600", probs[0])
        self.assertIn("tracked by git", probs[1])

    def test_creds_perms_are_checked_but_creds_tracking_is_not(self):
        # credentials.json lives outside the repo; only secret files go to is_tracked
        creds = self._mk(".credentials.json", 0o600)
        seen = []
        problems([], [], creds, is_tracked=lambda p: seen.append(p) or False)
        self.assertEqual(seen, [])

    def test_repo_secrets_are_checked_for_both_perms_and_tracking(self):
        repo_secret = self._mk("in-repo.env", 0o644)
        creds = self._mk(".credentials.json", 0o600)
        probs = problems([], [repo_secret], creds, is_tracked=lambda p: True)
        self.assertEqual(len(probs), 2)

    def test_clean_instance_has_no_problems(self):
        creds = self._mk(".credentials.json", 0o600)
        secret = self._mk("email.env", 0o600)
        self.assertEqual(problems([secret], [], creds, is_tracked=lambda p: False), [])


# --- FATAL: real env-files inside the checkout (R16/R17) ---------------------------


class TestRepoEnvFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_planted_real_env_is_found_and_is_fatal(self):
        # PLANT: exactly what R17 forbids — a real value living in deploy/env/
        real = self.dir / "email.env"
        real.write_text("IMAP_PASSWORD=hunter2\n")
        self.assertEqual(_repo_secret_candidates(self.dir), [real])
        probs = env_file_problems(_repo_secret_candidates(self.dir))
        self.assertEqual(len(probs), 1)
        self.assertIn(str(real), probs[0])

    def test_example_scaffolds_are_not_flagged(self):
        (self.dir / "email.env.example").write_text("IMAP_PASSWORD=CHANGEME\n")
        (self.dir / "xero.env.example").write_text("XERO_TOKEN=CHANGEME\n")
        self.assertEqual(_repo_secret_candidates(self.dir), [])
        self.assertEqual(env_file_problems(_repo_secret_candidates(self.dir)), [])

    def test_missing_env_dir_is_clean(self):
        self.assertEqual(_repo_secret_candidates(self.dir / "nope"), [])

    def test_real_env_is_fatal_even_when_perms_and_tracking_are_clean(self):
        # the pre-U6 checks would have passed this: 0600 and untracked. Existence alone
        # is the violation, because gitignore is not a barrier.
        real = self.dir / "email.env"
        real.write_text("X=1")
        os.chmod(real, 0o600)
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[real],
            creds=self.dir / "absent.json",
            hub_credentials=[],
            hub_content=[],
            hub_path_problem=None,
            origin_violations=[],
            is_tracked=lambda p: False,
        )
        self.assertEqual(len(fatal), 1)
        self.assertIn("scaffolds", fatal[0])


# --- FATAL: personal hub content inside the public checkout (R3/R16) ---------------


class TestHubContentInCheckout(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self._tmp.name) / "checkout")
        self.hubs = self.repo / "hubs"
        self.hubs.mkdir()
        (self.hubs / "README.md").write_text("# scaffold\n")
        (self.hubs / "_example-hub.md").write_text("# example\n")
        commit_all(self.repo, "scaffolds")

    def tearDown(self):
        self._tmp.cleanup()

    def test_scaffold_only_checkout_passes(self):
        # the state every fresh clone is in — not a violation
        self.assertEqual(hub_checkout_problems(self.hubs), [])

    def test_planted_hub_markdown_fails_naming_the_file(self):
        # PLANT: real personal content in the public checkout, gitignored in the real
        # repo — which is exactly why gitignore cannot be the barrier
        leak = self.hubs / "finance-and-tax.md"
        leak.write_text("# Finance\n\n- account 1234\n")
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn(str(leak), probs[0])

    def test_planted_content_in_a_subdirectory_is_found(self):
        # a hub that outgrew one file becomes a folder; the check must recurse
        nested = self.hubs / "home" / "notes.md"
        nested.parent.mkdir()
        nested.write_text("# Home\n")
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn(str(nested), probs[0])

    def test_missing_hubs_dir_is_clean(self):
        self.assertEqual(hub_checkout_problems(self.repo / "nope"), [])

    def test_unanswerable_is_reported_not_passed(self):
        # a hubs/ directory that is not inside any git repo: git cannot say what the
        # public repo carries, and "cannot tell" must never read as "clean"
        outside = Path(self._tmp.name) / "loose-hubs"
        outside.mkdir()
        (outside / "x.md").write_text("x")
        probs = hub_checkout_problems(outside)
        self.assertTrue(any("unverified" in p for p in probs))
        self.assertTrue(any(str(outside / "x.md") in p for p in probs))

    def test_message_names_the_remedy(self):
        probs = hub_content_problems(["finance.md"], Path("/repo/hubs"), [])
        self.assertIn("/repo/hubs/finance.md", probs[0])
        self.assertIn("make hub-init", probs[0])

    def test_the_remedy_says_hub_init_resumes_an_existing_store(self):
        # the state that produces this finding is usually a half-finished migration, so
        # "run `make hub-init`" alone reads as advice the operator already followed
        for probs in (
            hub_content_problems(["finance.md"], Path("/repo/hubs"), []),
            hub_content_problems(["finance.md"], Path("/repo/hubs"), ["finance.md"]),
        ):
            self.assertIn("interrupted migration", probs[0])
            self.assertIn("even though the hub repo already exists", probs[0])

    # --- the hole: content the public repo ALREADY tracks --------------------------

    def _track(self, rel: str, body: str = "# Personal\n", commit: bool = True) -> Path:
        """PLANT: personal hub content that is already in the public repo's index."""
        path = self.hubs / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        git("-C", str(self.repo), "add", "--", f"hubs/{rel}")
        if commit:
            commit_all(self.repo, f"track {rel}")
        return path

    def test_tracked_personal_content_is_fatal_not_exempt(self):
        # the check used to read "tracked under hubs/" as "scaffold", so the file
        # sitting IN the public repo was the one thing it waved through
        leak = self._track("personal.md")
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn(str(leak), probs[0])

    def test_the_tracked_message_names_git_rm_cached(self):
        # deleting the file is not the whole remedy — the index entry is what pushes
        leak = self._track("personal.md")
        probs = hub_checkout_problems(self.hubs)
        self.assertIn(f"git rm --cached {leak}", probs[0])
        self.assertIn("PUBLIC repo already tracks", probs[0])

    def test_staged_but_uncommitted_content_is_fatal_too(self):
        leak = self._track("personal.md", commit=False)
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn(f"git rm --cached {leak}", probs[0])

    def test_tracked_content_in_a_subdirectory_is_found(self):
        leak = self._track("trip/notes.md")
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn(str(leak), probs[0])

    def test_the_untracked_message_is_kept_for_untracked_content(self):
        (self.hubs / "loose.md").write_text("# Loose\n")
        probs = hub_checkout_problems(self.hubs)
        self.assertEqual(len(probs), 1)
        self.assertIn("make hub-init", probs[0])
        self.assertNotIn("git rm --cached", probs[0])

    def test_a_tracked_leak_reaches_the_fatal_list(self):
        self._track("personal.md")
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[],
            creds=self.repo / "absent.json",
            hub_credentials=[],
            hub_content=hub_checkout_problems(self.hubs),
            hub_path_problem=None,
            origin_violations=[],
            is_tracked=lambda p: False,
        )
        self.assertEqual(len(fatal), 1)
        self.assertIn("git rm --cached", fatal[0])


# --- FATAL: the hub path itself (R3) ----------------------------------------------


class TestResolveHubTarget(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        self.repo = self.home / "buzai"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_is_safe(self):
        target = resolve_hub_target(None, self.home, self.repo)
        self.assertIsNone(target.problem)
        self.assertEqual(target.path, self.home / "hubs")
        self.assertIn("default ~/hubs", target.description)

    def test_path_inside_the_checkout_is_fatal(self):
        # PLANT: the direct leak — hub content one `git add` from the public remote
        target = resolve_hub_target(str(self.repo / "hubs"), self.home, self.repo)
        self.assertIsNotNone(target.problem)
        self.assertIn("inside the repo checkout", target.problem)

    def test_path_containing_the_checkout_is_fatal(self):
        target = resolve_hub_target(str(self.home), self.home, self.repo)
        self.assertIn("contains the repo checkout", target.problem)

    def test_symlink_into_the_checkout_is_fatal(self):
        # the failure a lexical string comparison waves through
        inside = self.repo / "hubs"
        inside.mkdir()
        link = self.home / "hubs"
        link.symlink_to(inside)
        target = resolve_hub_target(None, self.home, self.repo)
        self.assertIn("inside the repo checkout", target.problem)

    def test_unresolvable_value_classifies_instead_of_raising(self):
        # the resolver's own entry point raises; this must return a finding so the
        # remaining leak checks still run
        target = resolve_hub_target("~someone/hubs", self.home, self.repo)
        self.assertIsNone(target.path)
        self.assertIn("~user", target.problem)

    def test_env_var_source_is_reported_for_the_journal(self):
        target = resolve_hub_target(str(self.home / "elsewhere"), self.home, self.repo)
        self.assertIn("BUZAI_HUBS_DIR", target.description)


# --- FATAL: the hub push credential (R15) ------------------------------------------


class TestHubTargetFromAWorktree(unittest.TestCase):
    """PLANT: the preflight run from a linked worktree, hub path inside the main checkout.

    The main checkout is a clone of the public repo too, so a hub there is the same leak
    as one inside the worktree (#22 added the check to `hub_paths`; #29 D7 wires it here).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.main = make_repo(self.root / "main")
        (self.main / "README.md").write_text("# main\n")
        commit_all(self.main)
        self.worktree = self.root / "wt"
        git("-C", str(self.main), "worktree", "add", "-q", "-b", "wt", str(self.worktree))

    def target(self, raw: str) -> HubTarget:
        return resolve_hub_target(raw, self.root / "home", self.worktree)

    def test_a_hub_inside_the_main_checkout_is_fatal(self):
        target = self.target(str(self.main / "hubs"))
        self.assertIsNotNone(target.problem)
        self.assertIn("inside the main checkout", target.problem)

    def test_a_hub_outside_both_is_fine(self):
        self.assertIsNone(self.target(str(self.root / "hubs")).problem)

    def test_an_unexpected_error_finding_the_main_checkout_is_fatal_not_a_crash(self):
        def boom(_):
            raise PermissionError("denied")

        with mock.patch("scripts.secrets_preflight.main_checkout", boom):
            target = self.target(str(self.root / "hubs"))
        self.assertIn("unverified rather than clean", target.problem or "")

    def test_a_main_checkout_that_cannot_be_found_is_fatal_not_clean(self):
        (self.worktree / ".git").write_text("gitdir: /nonexistent/worktrees/wt\n")
        target = self.target(str(self.root / "hubs"))
        self.assertIsNotNone(target.problem)
        self.assertIn("could not be ruled out", target.problem)


class TestHubCredential(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_tracked_by_a_repo_outside_the_checkout_is_detected(self):
        # THE anti-dead-no-op test. The prior bug in this script was a tracked-check fed
        # only paths inside the checkout; the hub deploy key lives at ~/.ssh/buzai-hub,
        # so a dotfiles repo at ~ is the repo that would publish it. `git -C REPO_ROOT`
        # can never see this file — if the check regresses to that, this test fails.
        dotfiles = make_repo(self.dir / "home")
        ssh = dotfiles / ".ssh"
        ssh.mkdir()
        key = ssh / "buzai-hub"
        key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        os.chmod(key, 0o600)
        commit_all(dotfiles, "track the deploy key")

        self.assertFalse(key.is_relative_to(REPO_ROOT))
        self.assertTrue(_git_tracked(key))
        self.assertEqual(len(tracked_problems([key], _git_tracked)), 1)

    def test_untracked_key_outside_any_repo_passes(self):
        key = self.dir / "buzai-hub"
        key.write_text("k")
        os.chmod(key, 0o600)
        self.assertFalse(_git_tracked(key))

    def test_present_but_untracked_inside_a_repo_passes(self):
        dotfiles = make_repo(self.dir / "home")
        key = dotfiles / "buzai-hub"
        key.write_text("k")
        self.assertFalse(_git_tracked(key))

    def test_loose_perms_on_the_key_are_fatal(self):
        key = self.dir / "buzai-hub"
        key.write_text("k")
        os.chmod(key, 0o644)
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[],
            creds=self.dir / "absent.json",
            hub_credentials=[key],
            hub_content=[],
            hub_path_problem=None,
            origin_violations=[],
            is_tracked=lambda p: False,
        )
        self.assertEqual(len(fatal), 1)
        self.assertIn("must be 0600", fatal[0])

    def test_absent_key_is_not_a_violation(self):
        # no hub remote configured yet is a legitimate state, not a missing credential
        absent = self.dir / "buzai-hub"
        seen = []
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[],
            creds=self.dir / "absent.json",
            hub_credentials=[absent],
            hub_content=[],
            hub_path_problem=None,
            origin_violations=[],
            is_tracked=lambda p: seen.append(p) or True,
        )
        self.assertEqual(fatal, [])
        self.assertEqual(seen, [])  # an absent file is never asked about


# --- FATAL: a credential helper on the PUBLIC origin (R3/R4) -----------------------


class TestOriginCredentialHelper(unittest.TestCase):
    """The check itself is U3's (`hub_remote.origin_credential_violations`); what is
    proven here is that it is wired into the fatal list and fires on a planted helper."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self._tmp.name) / "checkout")
        git("-C", str(self.repo), "remote", "add", "origin", "https://example.invalid/buzai.git")

    def tearDown(self):
        self._tmp.cleanup()

    def _violations(self):
        # imported *through* secrets_preflight: the wiring is the thing under test
        return origin_credential_violations(self.repo, real_git)

    def test_clean_checkout_has_no_violation(self):
        self.assertEqual(self._violations(), [])

    def test_planted_helper_on_the_public_origin_fires(self):
        # PLANT: a helper that would hand this instance push access to the public repo —
        # the assumption the whole structural barrier rests on
        git("-C", str(self.repo), "config", "credential.helper", "store")
        violations = self._violations()
        self.assertEqual(len(violations), 1)
        self.assertIn("credential helper", violations[0])

    def test_a_planted_helper_reaches_the_fatal_list(self):
        git("-C", str(self.repo), "config", "credential.helper", "store")
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[],
            creds=self.repo / "absent.json",
            hub_credentials=[],
            hub_content=[],
            hub_path_problem=None,
            origin_violations=self._violations(),
            is_tracked=lambda p: False,
        )
        self.assertEqual(len(fatal), 1)
        self.assertIn("credential helper", fatal[0])


# --- WARNING: durability conditions that must NOT block start ----------------------


class TestDurabilityWarnings(unittest.TestCase):
    HUB = Path("/srv/someone/hubs")

    def test_no_remote_within_the_grace_period_is_quiet(self):
        state = HubState(
            exists=True, is_repo=True, commits=1, created=NOW - timedelta(hours=2), remotes=()
        )
        self.assertIsNone(stale_remote_warning(self.HUB, state, NOW))

    def test_no_remote_past_the_grace_period_warns_with_the_commit_count(self):
        state = HubState(
            exists=True, is_repo=True, commits=7, created=NOW - timedelta(days=30), remotes=()
        )
        warning = stale_remote_warning(self.HUB, state, NOW)
        self.assertIn("7 commit(s)", warning)
        self.assertIn("NO remote", warning)

    def test_a_configured_remote_silences_the_stale_warning(self):
        state = HubState(
            exists=True,
            is_repo=True,
            commits=7,
            created=NOW - timedelta(days=30),
            remotes=("origin",),
        )
        self.assertIsNone(stale_remote_warning(self.HUB, state, NOW))

    def test_zero_commits_is_not_a_durability_problem(self):
        # a store initialized but not yet written to has nothing to lose
        state = HubState(exists=True, is_repo=True, commits=0, created=NOW - timedelta(days=90))
        self.assertIsNone(stale_remote_warning(self.HUB, state, NOW))

    def test_unknown_creation_time_still_warns(self):
        state = HubState(exists=True, is_repo=True, commits=3, created=None)
        self.assertIn("creation time unknown", stale_remote_warning(self.HUB, state, NOW))

    def test_backlog_warning_reports_count_and_age(self):
        backlog = Backlog(
            pending=(("abc123", NOW - timedelta(days=3)), ("def456", NOW - timedelta(days=1))),
            last_error="deploy key rejected",
        )
        warning = backlog_warning(HubState(is_repo=True, backlog=backlog), NOW)
        self.assertIn("2 hub commit(s)", warning)
        self.assertIn("3.0 day(s)", warning)
        self.assertIn("deploy key rejected", warning)

    def test_empty_backlog_is_quiet(self):
        self.assertIsNone(backlog_warning(HubState(is_repo=True), NOW))

    def test_dirty_tree_warns_and_names_paths(self):
        state = HubState(is_repo=True, dirty=("finance-and-tax.md", "home.md"))
        self.assertIn("finance-and-tax.md", dirty_warning(self.HUB, state))

    def test_clean_tree_is_quiet(self):
        self.assertIsNone(dirty_warning(self.HUB, HubState(is_repo=True)))

    def test_nested_repo_warns(self):
        state = HubState(is_repo=True, enclosing_repo="/srv/someone")
        self.assertIn("/srv/someone", nested_repo_warning(self.HUB, state))

    def test_no_enclosing_repo_is_quiet(self):
        self.assertIsNone(nested_repo_warning(self.HUB, HubState(is_repo=True)))

    def test_warnings_for_collects_every_condition(self):
        state = HubState(
            exists=True,
            is_repo=True,
            commits=4,
            created=NOW - timedelta(days=60),
            backlog=Backlog(pending=(("abc", NOW - timedelta(days=2)),)),
            dirty=("home.md",),
            enclosing_repo="/srv/someone",
        )
        self.assertEqual(len(warnings_for(self.HUB, state, NOW)), 4)

    def test_warnings_for_is_silent_on_a_fresh_instance(self):
        # nothing initialized yet: legitimately empty, not a violation
        self.assertEqual(warnings_for(self.HUB, HubState(), NOW), [])

    def test_unreadable_worktree_warns_rather_than_failing(self):
        state = HubState(is_repo=True, inspect_error="fatal: not a git repository")
        self.assertEqual(len(warnings_for(self.HUB, state, NOW)), 1)

    def test_garbled_marker_warns_rather_than_silently_disabling_the_check(self):
        state = HubState(is_repo=True, marker_error="marker unreadable")
        warns = warnings_for(self.HUB, state, NOW)
        self.assertTrue(any("grace period cannot be judged" in w for w in warns))

    def test_grace_period_is_a_week(self):
        self.assertEqual(REMOTE_GRACE_SECONDS, 7 * 24 * 3600.0)


# --- WARNING: proven not to block service start ------------------------------------


class TestWarningsDoNotBlockStart(unittest.TestCase):
    TARGET = HubTarget(Path("/srv/someone/hubs"), "/srv/someone/hubs (from default ~/hubs)")

    def _run(self, findings):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = report(self.TARGET, findings)
        return code, out.getvalue(), err.getvalue()

    def test_warnings_alone_exit_zero(self):
        # A fatal durability check would fail every retry until a human fixes it,
        # turning degraded knowledge into a total assistant outage
        code, out, err = self._run(Findings(warnings=("nothing has been pushed off-box",)))
        self.assertEqual(code, 0)
        self.assertIn("WARN: nothing has been pushed off-box", err)
        self.assertIn("secrets-preflight OK", out)
        self.assertIn("start not blocked", out)

    def test_every_warning_is_reported_loudly(self):
        code, _, err = self._run(Findings(warnings=("a", "b", "c")))
        self.assertEqual(code, 0)
        self.assertEqual(err.count("secrets-preflight WARN:"), 3)

    def test_a_leak_condition_blocks_start(self):
        code, out, err = self._run(Findings(fatal=("a real .env is in the checkout",)))
        self.assertEqual(code, 1)
        self.assertIn("FAIL: a real .env is in the checkout", err)
        self.assertNotIn("secrets-preflight OK", out)

    def test_warnings_are_still_reported_alongside_a_fatal(self):
        code, _, err = self._run(Findings(fatal=("leak",), warnings=("backlog",)))
        self.assertEqual(code, 1)
        self.assertIn("WARN: backlog", err)
        self.assertIn("FAIL: leak", err)

    def test_the_resolved_hub_path_is_always_printed(self):
        # a store mismatch between the unit and the owner's shell must be visible in the
        # journal, on every start, whether or not anything is wrong
        _, out, _ = self._run(Findings())
        self.assertIn("hubs resolve to /srv/someone/hubs", out)

    def test_clean_instance_says_so(self):
        code, out, _ = self._run(Findings())
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("secrets-preflight OK"))


# --- the collectors, against a real (local, network-free) hub repo -----------------


class TestInspectHub(unittest.TestCase):
    """Proves the gatherers are fed state that can actually differ — the pure warning
    functions above are only meaningful if something real reaches them."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.hub = make_repo(self.root / "hubs")
        (self.hub / "home.md").write_text("# Home\n")
        commit_all(self.hub, "first hub entry")

    def tearDown(self):
        self._tmp.cleanup()

    def test_reads_commits_remotes_and_clean_tree(self):
        state = inspect_hub(self.hub, real_git)
        self.assertTrue(state.exists and state.is_repo)
        self.assertEqual(state.commits, 1)
        self.assertEqual(state.remotes, ())
        self.assertEqual(state.dirty, ())
        self.assertIsNone(state.enclosing_repo)

    def test_planted_dirty_file_reaches_the_warning(self):
        (self.hub / "finance.md").write_text("# Finance\n")
        state = inspect_hub(self.hub, real_git)
        self.assertIn("finance.md", state.dirty)
        self.assertIsNotNone(dirty_warning(self.hub, state))

    def test_planted_remote_silences_the_stale_warning(self):
        git("-C", str(self.hub), "remote", "add", "origin", "ssh://host.invalid/hubs.git")
        self.assertEqual(inspect_hub(self.hub, real_git).remotes, ("origin",))

    def test_planted_outer_repo_reaches_the_nested_warning(self):
        # PLANT: a dotfiles repo at the level above ~/hubs
        outer = make_repo(self.root)
        state = inspect_hub(self.hub, real_git)
        self.assertEqual(Path(state.enclosing_repo).resolve(), outer.resolve())
        self.assertIsNotNone(nested_repo_warning(self.hub, state))

    def test_an_old_store_with_no_remote_warns_but_does_not_block_start(self):
        # the end-to-end durability path: real repo -> real state -> warning -> exit 0
        marker = self.hub / ".buzai" / "remote-expected"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"# created\n{(NOW - timedelta(days=40)).isoformat()}\n")
        state = inspect_hub(self.hub, real_git)
        warns = warnings_for(self.hub, state, NOW)
        self.assertTrue(any("NO remote" in w for w in warns))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = report(HubTarget(self.hub, str(self.hub)), Findings(warnings=tuple(warns)))
        self.assertEqual(code, 0)

    def test_missing_hub_dir_is_a_note_not_a_warning(self):
        absent = self.root / "nope"
        state = inspect_hub(absent, real_git)
        self.assertFalse(state.exists)
        self.assertEqual(warnings_for(absent, state, NOW), [])
        self.assertIn("does not exist yet", notes_for(absent, state)[0])

    def test_directory_that_is_not_a_repo_is_a_note_not_a_warning(self):
        plain = self.root / "plain"
        plain.mkdir()
        state = inspect_hub(plain, real_git)
        self.assertTrue(state.exists)
        self.assertFalse(state.is_repo)
        self.assertEqual(warnings_for(plain, state, NOW), [])
        self.assertIn("not a git repository", notes_for(plain, state)[0])

    def test_marker_roundtrip_and_garbled_marker(self):
        marker = self.hub / ".buzai" / "remote-expected"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"# comment\n{NOW.isoformat()}\n")
        self.assertEqual(read_marker(self.hub), (NOW, ""))
        marker.write_text("# only a comment\n")
        created, error = read_marker(self.hub)
        self.assertIsNone(created)
        self.assertIn("unreadable", error)

    def test_no_marker_is_neither_a_timestamp_nor_an_error(self):
        self.assertEqual(read_marker(self.hub), (None, ""))

    def test_enclosing_repo_is_none_when_hub_is_its_own_repo_only(self):
        # asked from the parent, so the hub's own repo can never be the answer
        self.assertIsNone(enclosing_repo(self.hub, real_git))


class TestCredentialUsability(unittest.TestCase):
    """The perms check asks whether credentials.json is SAFE; this asks whether it WORKS.

    Only the first was ever asked, which is how a live instance sat dead for nine days:
    the OAuth tokens were emptied in place, the file stayed present and 0600, the
    preflight stayed green, and every start failed at `claude remote-control` with "You
    must be logged in". Nothing in the journal said why.
    """

    CREDS = Path("/srv/example/.claude/.credentials.json")

    def warn(self, text):
        return credential_warning(text, self.CREDS)

    def oauth(self, **tokens):
        return json.dumps({"claudeAiOauth": tokens})

    def test_the_emptied_token_shape_that_caused_the_outage_is_named(self):
        # exactly what was on disk: present, 0600, parseable, and useless
        w = self.warn(self.oauth(accessToken="", refreshToken=""))
        self.assertIsNotNone(w)
        self.assertIn("make auth", w)

    def test_a_usable_access_token_is_silent(self):
        self.assertIsNone(self.warn(self.oauth(accessToken="tok", refreshToken="")))

    def test_a_usable_refresh_token_alone_is_silent(self):
        # an expired access token still refreshes; that is not an outage
        self.assertIsNone(self.warn(self.oauth(accessToken="", refreshToken="tok")))

    def test_whitespace_is_not_a_token(self):
        self.assertIsNotNone(self.warn(self.oauth(accessToken="   ", refreshToken="")))

    def test_a_missing_file_says_so(self):
        self.assertIn("make auth", self.warn(None))

    def test_unparseable_json_says_so(self):
        self.assertIn("JSON", self.warn("{not json"))

    def test_an_unrecognized_auth_shape_stays_silent(self):
        # saying nothing beats guessing: a wrong warning here teaches the operator to
        # ignore the one that matters
        self.assertIsNone(self.warn(json.dumps({"someOtherAuth": {"key": "v"}})))
        self.assertIsNone(self.warn(json.dumps({})))

    def test_no_warning_ever_carries_a_token_value(self):
        secret = "sk-ant-oat01-DO-NOT-ECHO"
        for text in (self.oauth(accessToken=secret, refreshToken=""), "{" + secret):
            w = self.warn(text) or ""
            self.assertNotIn(secret, w)

    def test_reader_maps_absent_and_unreadable_to_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(read_credentials(Path(d) / "nope.json"))


# --- the WIRING: assess() / main(), with the real composition ----------------------
#
# Every individual check above is well tested. `assess()` is what actually decides
# whether the service starts, and until now nothing exercised it: a check composed with
# the wrong constant, or dropped from the list entirely, would leave this whole file
# green while the deployed preflight stopped catching leaks. That is the dead-no-op
# failure class the module docstring warns about, one level up.
#
# So each test below plants ONE real violation under a tempdir, drives it through
# `main()` -> `assess()` -> `report()`, and asserts the composed verdict. Delete any
# line from `assess()`'s `fatal_problems(...)` call and the matching test fails.


class AssessCompositionCase(unittest.TestCase):
    """A whole fake instance in a tempdir: never the real home, checkout, or secrets.

    The fixture is a base class rather than the test class so a plant can be added in a
    subclass without re-running every test that already lives on it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.now = datetime.now(UTC)

        self.home = self.root / "home"
        self.home.mkdir()
        self.checkout = make_repo(self.root / "checkout")
        git("-C", str(self.checkout), "remote", "add", "origin", "https://example.invalid/b.git")
        self.hubs = self.checkout / "hubs"
        self.hubs.mkdir()
        (self.hubs / "README.md").write_text("# scaffold\n")
        (self.hubs / "_example-hub.md").write_text("# example\n")
        self.env_dir = self.checkout / "deploy" / "env"
        self.env_dir.mkdir(parents=True)
        (self.env_dir / "email.env.example").write_text("IMAP_PASSWORD=CHANGEME\n")
        commit_all(self.checkout, "scaffolds")

        self.secrets = self.home / ".config" / "buzai" / "secrets"
        self.secrets.mkdir(parents=True)
        self.creds = self.home / ".claude" / ".credentials.json"
        self.creds.parent.mkdir(parents=True)
        self.creds.write_text("{}")
        os.chmod(self.creds, 0o600)
        self.hub_key = self.home / ".ssh" / "buzai-hub"
        self.hub_key.parent.mkdir(parents=True)
        self.environ: dict[str, str] = {}

    def tearDown(self):
        self._tmp.cleanup()

    def seams(self, **overrides):
        seams = {
            "environ": self.environ,
            "home": self.home,
            "repo_root": self.checkout,
            "secrets_dir": self.secrets,
            "creds": self.creds,
            "env_dir": self.env_dir,
            "scaffold_dir": self.hubs,
            "hub_key": self.hub_key,
            "sudo_probe": lambda: False,
        }
        seams.update(overrides)
        return seams

    def findings(self, **overrides) -> Findings:
        return assess(self.now, **self.seams(**overrides))[1]

    def run_main(self, **overrides):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([], **self.seams(**overrides))
        return code, out.getvalue(), err.getvalue()

    def assert_only_fatal(self, needle: str) -> None:
        """One planted violation -> exactly one fatal finding, and start is blocked."""
        findings = self.findings()
        self.assertEqual(len(findings.fatal), 1, findings.fatal)
        self.assertIn(needle, findings.fatal[0])
        self.assertTrue(findings.blocks_start)
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(f"secrets-preflight FAIL: {findings.fatal[0]}", err)


class TestAssessComposition(AssessCompositionCase):
    # --- the clean and warning-only baselines --------------------------------------

    def test_a_clean_instance_passes(self):
        findings = self.findings()
        self.assertEqual(findings.fatal, ())
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("secrets-preflight OK", out)

    def test_emptied_credentials_warn_through_assess_and_never_block_start(self):
        """PLANT: the nine-day outage's exact on-disk shape.

        A logged-out instance already fails at ExecStart; making this fatal would only
        add a second way to die, and if the check ever misread a working file, a fatal
        would keep a healthy assistant off the air until someone fixed it. The value is
        that the journal names the cause instead of leaving an operator to infer it from a
        restart loop.
        """
        self.creds.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": ""}})
        )
        os.chmod(self.creds, 0o600)

        findings = self.findings()

        self.assertTrue([w for w in findings.warnings if "no usable token" in w], findings.warnings)
        self.assertEqual(findings.fatal, ())
        self.assertFalse(findings.blocks_start)
        code, _, _ = self.run_main()
        self.assertEqual(code, 0)

    def test_a_durability_warning_composed_through_assess_still_exits_zero(self):
        # PLANT: a real hub repo with commits, no remote, and a marker old enough to
        # clear the grace period. Warning, never fatal — a fatal would turn "knowledge is
        # not backed up" into "the assistant is down until someone fixes it".
        hub = make_repo(self.home / "hubs")
        (hub / "home.md").write_text("# Home\n")
        marker = hub / ".buzai" / "remote-expected"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"# created\n{(self.now - timedelta(days=40)).isoformat()}\n")
        commit_all(hub, "first hub entry")

        findings = self.findings()
        self.assertEqual(findings.fatal, ())
        self.assertTrue(any("NO remote" in w for w in findings.warnings))
        code, out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("secrets-preflight WARN:", err)
        self.assertIn("start not blocked", out)

    # --- one planted leak per check `assess()` is supposed to compose ---------------

    def test_a_loose_secret_file_reaches_the_verdict(self):
        secret = self.secrets / "email.env"
        secret.write_text("IMAP_PASSWORD=hunter2\n")
        os.chmod(secret, 0o644)
        self.assert_only_fatal("must be 0600")

    def test_loose_credentials_json_reaches_the_verdict(self):
        os.chmod(self.creds, 0o644)
        self.assert_only_fatal(f"{self.creds} is 0o644")

    def test_a_real_env_file_in_the_checkout_reaches_the_verdict(self):
        real = self.env_dir / "email.env"
        real.write_text("IMAP_PASSWORD=hunter2\n")
        os.chmod(real, 0o600)  # perms are clean: existence alone is the violation
        self.assert_only_fatal("*.env.example scaffolds")

    def test_untracked_hub_content_in_the_checkout_reaches_the_verdict(self):
        (self.hubs / "finance-and-tax.md").write_text("# Finance\n")
        self.assert_only_fatal("personal hub content inside the public checkout")

    def test_tracked_hub_content_in_the_checkout_reaches_the_verdict(self):
        # PLANT: the P0 hole, end to end. Already in the public repo's index, and the
        # composed preflight must refuse to start rather than exempt it.
        leak = self.hubs / "personal.md"
        leak.write_text("# Personal\n")
        git("-C", str(self.checkout), "add", "--", "hubs/personal.md")
        commit_all(self.checkout, "oops")
        self.assert_only_fatal(f"git rm --cached {leak}")

    def test_a_loose_hub_deploy_key_reaches_the_verdict(self):
        self.hub_key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        os.chmod(self.hub_key, 0o644)
        self.assert_only_fatal(f"{self.hub_key} is 0o644")

    def test_a_tracked_hub_deploy_key_reaches_the_verdict(self):
        # the key lives outside the checkout, so only a repo at ~ can track it — the
        # exact case a `git -C REPO_ROOT` tracked-check could never see
        dotfiles = make_repo(self.home)
        self.hub_key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        os.chmod(self.hub_key, 0o600)
        git("-C", str(dotfiles), "add", "--", ".ssh/buzai-hub")
        commit_all(dotfiles, "track the deploy key")
        self.assert_only_fatal("tracked by git")

    def test_a_hub_path_inside_the_checkout_reaches_the_verdict(self):
        self.environ["BUZAI_HUBS_DIR"] = str(self.checkout / "hubs")
        self.assert_only_fatal("inside the repo checkout")

    def test_a_credential_helper_on_the_public_origin_reaches_the_verdict(self):
        git("-C", str(self.checkout), "config", "credential.helper", "store")
        self.assert_only_fatal("credential helper")

    # --- the seams are seams, not a second implementation --------------------------

    def test_the_resolved_hub_target_is_reported_from_the_injected_environment(self):
        self.environ["BUZAI_HUBS_DIR"] = str(self.root / "elsewhere")
        target, _ = assess(self.now, **self.seams())
        self.assertEqual(target.path, self.root / "elsewhere")
        self.assertIn("BUZAI_HUBS_DIR", target.description)

    def test_every_planted_leak_at_once_is_reported_together(self):
        # nothing short-circuits: one fatal finding must not hide the others
        os.chmod(self.creds, 0o644)
        (self.hubs / "finance-and-tax.md").write_text("# Finance\n")
        git("-C", str(self.checkout), "config", "credential.helper", "store")
        findings = self.findings()
        self.assertEqual(len(findings.fatal), 3, findings.fatal)

    # --- the wedge: an interrupted migration must have a way out --------------------

    def test_the_remedy_the_preflight_names_actually_unblocks_the_service(self):
        """PLANT: hub repo already created, personal content still in the checkout.

        The preflight is right to block — the content IS a leak — but `make hub-init`
        used to report "exists" and stop, so nothing could clear it and
        every retried start failed the same way. This drives both halves.
        """
        hub = make_repo(self.home / "hubs")
        (hub / "README.md").write_text("# Hub store\n")
        commit_all(hub, "seeded")
        leak = self.hubs / "finance-and-tax.md"
        leak.write_text("# Finance\n\n- account 1234\n")

        blocked, _, err = self.run_main()
        self.assertEqual(blocked, 1)
        self.assertIn("make hub-init", err)
        self.assertIn("interrupted migration", err)

        result = initialize(hub, self.hubs, self.now)

        self.assertEqual(result.status, "resumed")
        self.assertFalse(leak.exists())
        self.assertEqual((hub / "finance-and-tax.md").read_text(), "# Finance\n\n- account 1234\n")
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)


class TestTimeoutsDegradeInTheDirectionTheCheckDemands(unittest.TestCase):
    """PLANT: a git that never returns, on the `ExecStartPre` path.

    Unbounded, this is a hung start on every retry, keeping the assistant off the air.
    Bounded, what matters is the direction each check degrades in: a leak check that
    cannot answer must NOT pass, and a durability check that cannot answer must warn
    rather than take the assistant down with it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.slow = self.root / "slow-git"
        self.slow.write_text("#!/bin/sh\nsleep 2\n")
        self.slow.chmod(0o755)
        self.key = self.root / "buzai-hub"
        self.key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        os.chmod(self.key, 0o600)

    def tracked(self, path):
        return _git_tracked(path, git_bin=str(self.slow), timeout=0.3)

    # --- leak checks fail closed ---------------------------------------------------

    def test_a_hung_tracking_check_answers_with_a_reason_not_with_false(self):
        started = time.monotonic()
        answer = self.tracked(self.key)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIsInstance(answer, str)
        self.assertIn("timed out", answer)

    def test_a_hung_tracking_check_is_fatal_rather_than_clean(self):
        probs = tracked_problems([self.key], self.tracked)
        self.assertEqual(len(probs), 1)
        self.assertIn("unverified rather than clean", probs[0])

    def test_it_reaches_the_fatal_list_and_blocks_start(self):
        fatal = fatal_problems(
            secret_files=[],
            repo_secrets=[],
            creds=self.root / "absent.json",
            hub_credentials=[self.key],
            hub_content=[],
            hub_path_problem=None,
            origin_violations=[],
            is_tracked=self.tracked,
        )
        self.assertEqual(len(fatal), 1, fatal)
        self.assertTrue(Findings(tuple(fatal)).blocks_start)

    def test_a_missing_git_is_also_unverified_rather_than_clean(self):
        answer = _git_tracked(self.key, git_bin=str(self.root / "no-such-git"), timeout=0.3)
        self.assertIsInstance(answer, str)
        self.assertIn("cannot run", answer)

    def test_a_hung_index_read_leaves_the_checkout_content_check_unverified(self):
        hubs = self.root / "hubs"
        hubs.mkdir()
        (hubs / "finance.md").write_text("# Finance\n")
        probs = hub_checkout_problems(hubs, str(self.slow), 0.3)
        self.assertTrue(any("unverified rather than clean" in p for p in probs), probs)
        self.assertTrue(any(str(hubs / "finance.md") in p for p in probs), probs)

    # --- durability checks warn ----------------------------------------------------

    def test_a_hung_hub_read_warns_and_does_not_block_start(self):
        hub = make_repo(self.root / "hubs")
        (hub / "home.md").write_text("# Home\n")
        commit_all(hub, "first hub entry")

        state = inspect_hub(hub, real_git, git_bin=str(self.slow), timeout=0.3)

        self.assertIn("timed out", state.inspect_error)
        warns = warnings_for(hub, state, NOW)
        self.assertTrue(any("timed out" in w for w in warns), warns)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = report(HubTarget(hub, str(hub)), Findings(warnings=tuple(warns)))
        self.assertEqual(code, 0)
        self.assertIn("secrets-preflight WARN", err.getvalue())


class TestANaiveStoredTimestampCannotBlockStart(AssessCompositionCase):
    """PLANT: a real hub store whose two stored timestamps have no UTC offset.

    `.buzai/remote-expected` and `.git/buzai/push-backlog.json` are plain files inside the
    owner's own repo. Hand-edited, restored from an older format, or written by a future
    code path, either can end up naive — and both are subtracted from an aware `now`
    inside WARNING-path checks (`stale_remote_warning`, `backlog_warning`) that
    `ExecStartPre` runs on every service start. Naive minus aware raises `TypeError`,
    which nothing on that path catches: the preflight died, `ExecStartPre` failed, and
    every retry failed the same way, keeping the assistant off the air — a *durability*
    condition, which cannot leak anything, taking the whole assistant offline. That is
    the exact inversion of the fatal/warning split this module exists to enforce.

    Fixed at the boundary in both readers (`hub_init.parse_marker` raises `ValueError`,
    `hub_commit.read_backlog` drops the entry), which is why this asserts on WHERE the
    save happened: the backstop in `durability_report` must not be what caught it.

    Verified against the unfixed version: `main()` raised `TypeError: can't subtract
    offset-naive and offset-aware datetimes` out of `assess`, so `ExecStartPre` failed.
    """

    def plant_naive_store(self):
        hub = make_repo(self.home / "hubs")
        (hub / "home.md").write_text("# Home\n")
        marker = hub / ".buzai" / "remote-expected"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"# created\n{(self.now - timedelta(days=40)).replace(tzinfo=None)}\n")
        commit_all(hub, "first hub entry")
        backlog = hub / ".git" / "buzai" / "push-backlog.json"
        backlog.parent.mkdir(parents=True, exist_ok=True)
        backlog.write_text(
            '{"pending": [{"commit": "deadbee", "recorded_at": "2026-08-05T12:00:00"}], '
            '"last_error": "offline", "last_attempt": "2026-08-05T12:00:00"}'
        )
        return hub

    def test_the_planted_timestamps_really_are_naive(self):
        # without this the class would pass against a store that never carried the fault
        hub = self.plant_naive_store()
        self.assertNotIn("+00:00", (hub / ".buzai" / "remote-expected").read_text())
        self.assertIsNone(
            datetime.fromisoformat(
                json.loads((hub / ".git" / "buzai" / "push-backlog.json").read_text())["pending"][
                    0
                ]["recorded_at"]
            ).tzinfo
        )

    def test_service_start_is_not_blocked(self):
        self.plant_naive_store()
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertIn("secrets-preflight OK", out)

    def test_the_boundary_caught_it_not_the_backstop(self):
        # the backstop is defence in depth; if it is doing this job, the readers are not
        self.plant_naive_store()
        _, _, err = self.run_main()
        self.assertNotIn("durability checks could not be completed", err)

    def test_the_garbled_marker_is_reported_as_a_warning(self):
        self.plant_naive_store()
        warnings = self.findings().warnings
        self.assertTrue(any("unreadable" in w for w in warnings), warnings)
        self.assertTrue(any("grace period cannot be judged" in w for w in warnings), warnings)

    def test_the_naive_backlog_entry_is_dropped_rather_than_reported(self):
        self.plant_naive_store()
        self.assertFalse(any("not reached the remote" in w for w in self.findings().warnings))

    def test_an_aware_backlog_entry_is_still_warned_about(self):
        # the guard: dropping must not become "the backlog warning never fires"
        hub = self.plant_naive_store()
        (hub / ".git" / "buzai" / "push-backlog.json").write_text(
            '{"pending": [{"commit": "deadbee", "recorded_at": "2026-08-05T12:00:00+00:00"}], '
            '"last_error": "offline", "last_attempt": null}'
        )
        self.assertTrue(
            any("not reached the remote" in w for w in self.findings().warnings),
            self.findings().warnings,
        )


class TestAnUnexpectedDurabilityFailureDegradesToAWarning(AssessCompositionCase):
    """PLANT: a durability reader that raises an exception nothing on that path catches.

    Defence in depth behind the two boundary fixes above. Every anticipated failure — a
    hung git, an unparseable marker — already degrades correctly and has its own test;
    this is the backstop for the *unanticipated* one, which is what a naive stored
    timestamp was until it was found. `ExecStartPre` failure blocks service start and
    every retry fails the same way, so no bug on the durability path
    may be able to reach that outcome: nothing there can leak, so nothing there is worth
    ending the assistant over.

    The runner raises only for calls targeting the hub store, so the FATAL path — which
    uses the same runner against the checkout — is untouched and can still be asserted on.

    Verified against the unfixed version (no try/except in `assess`): `main()` propagated
    `RuntimeError` and `ExecStartPre` failed.
    """

    def exploding_runner(self, hub):
        def runner(args, env, timeout):
            if str(hub) in " ".join(args):
                raise RuntimeError("the hub reader blew up")
            return real_git(args, env, timeout)

        return runner

    def planted(self):
        hub = make_repo(self.home / "hubs")
        (hub / "home.md").write_text("# Home\n")
        commit_all(hub, "first hub entry")
        return hub, self.exploding_runner(hub)

    def test_it_warns_and_exits_zero(self):
        _, runner = self.planted()
        code, out, err = self.run_main(runner=runner)
        self.assertEqual(code, 0, err)
        self.assertIn("durability checks could not be completed", err)
        self.assertIn("RuntimeError", err)
        self.assertIn("secrets-preflight OK", out)

    def test_it_is_a_warning_and_never_a_fatal(self):
        _, runner = self.planted()
        findings = self.findings(runner=runner)
        self.assertEqual(findings.fatal, ())
        self.assertFalse(findings.blocks_start)
        self.assertEqual(len(findings.warnings), 1, findings.warnings)

    def test_a_planted_leak_still_blocks_start_alongside_it(self):
        # the guard: the backstop must not have softened the FATAL half
        _, runner = self.planted()
        (self.hubs / "finance-and-tax.md").write_text("# Finance\n")
        code, _, err = self.run_main(runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("secrets-preflight FAIL", err)
        self.assertIn("finance-and-tax.md", err)
        self.assertIn("durability checks could not be completed", err)

    def test_a_leak_check_that_cannot_answer_is_still_fatal(self):
        # the other half of the guard: "cannot tell" on the leak side never reads as clean
        self.hub_key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        os.chmod(self.hub_key, 0o600)
        findings = self.findings(is_tracked=lambda p: "git could not say")
        self.assertTrue(findings.blocks_start)
        self.assertTrue(any("unverified rather than clean" in f for f in findings.fatal))


# --- FATAL: GitHub account credentials beyond a helper (#29) -----------------------
#
# Each test plants ONE route by which a deployment could publish to GitHub without a
# credential helper, and asserts the finding names the kind of credential and never its
# value. Canary values are invented and assembled at run time, so no fixture holds a
# token-shaped literal and a leak of the canary into any message is caught.

CANARY = "canary" + secrets.token_hex(8)


def token_url(host: str = "example.invalid", path: str = "b.git") -> str:
    return f"https://someone:{CANARY}@{host}/{path}"


class AccountCredentialCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.repo = make_repo(self.root / "checkout")
        git("-C", str(self.repo), "remote", "add", "origin", "https://example.invalid/b.git")
        self.home = self.root / "home"
        self.home.mkdir()
        self.environ: dict[str, str] = {}

    def config(self, *args: str) -> None:
        git("-C", str(self.repo), "config", *args)

    def violations(self, runner=real_git) -> list[str]:
        return account_credential_violations(
            self.repo, runner, home=self.home, environ=self.environ
        )

    def assert_findings(self, count: int, *needles: str) -> list[str]:
        found = self.violations()
        self.assertEqual(len(found), count, found)
        for needle in needles:
            self.assertTrue(any(needle in f for f in found), (needle, found))
        for f in found:
            self.assertNotIn(CANARY, f)
        return found


class TestGitCredentialRoutes(AccountCredentialCase):
    def test_a_clean_https_origin_has_no_finding(self):
        self.assertEqual(self.violations(), [])

    def test_a_token_in_the_origin_url_is_one_finding_without_the_token(self):
        git("-C", str(self.repo), "remote", "set-url", "origin", token_url())
        self.assert_findings(1, "remote.origin.url embeds a credential")

    def test_a_pushurl_to_another_url_is_a_redirect(self):
        self.config("remote.origin.pushurl", "ssh://git@other.invalid/b.git")
        found = self.assert_findings(1, "redirected", "remote.origin.pushurl")
        self.assertNotIn("other.invalid", found[0])

    def test_a_pushurl_with_a_token_is_both_findings(self):
        self.config("remote.origin.pushurl", token_url())
        self.assert_findings(2, "remote.origin.pushurl embeds a credential", "redirected")

    def test_a_push_insteadof_rewrite_names_its_shape_not_its_base(self):
        self.config("url.ssh://git@other.invalid/.pushInsteadOf", "https://example.invalid/")
        found = self.assert_findings(1, "a url.<base>.pushInsteadOf rewrite")
        self.assertNotIn("other.invalid", found[0])

    def test_a_plain_insteadof_rewrite_redirects_pushes_too(self):
        self.config("url.ssh://git@other.invalid/.insteadOf", "https://example.invalid/")
        self.assert_findings(1, "a url.<base>.insteadOf rewrite")

    def test_a_rewrite_that_injects_a_token_is_reported_without_it(self):
        self.config(
            f"url.https://someone:{CANARY}@example.invalid/.pushInsteadOf",
            "https://example.invalid/",
        )
        self.assert_findings(2, "effective push URL embeds a credential", "redirected")

    def test_a_rewrite_for_an_unrelated_host_is_not_a_finding(self):
        self.config("url.ssh://git@other.invalid/.pushInsteadOf", "https://unrelated.invalid/")
        self.assertEqual(self.violations(), [])

    def test_a_pushurl_equal_to_the_url_is_not_a_finding(self):
        self.config("remote.origin.pushurl", "https://example.invalid/b.git")
        self.assertEqual(self.violations(), [])

    def test_the_no_push_hardening_idiom_is_not_a_finding(self):
        self.config("remote.origin.pushurl", "no_push")
        self.assertEqual(self.violations(), [])

    def test_a_token_in_a_second_remote_is_a_finding(self):
        git("-C", str(self.repo), "remote", "add", "fork", token_url(path="f.git"))
        self.assert_findings(1, "remote.fork.url embeds a credential")

    def test_core_askpass_is_a_finding_without_its_value(self):
        self.config("core.askPass", f"/opt/{CANARY}-askpass")
        self.assert_findings(1, "core.askPass is configured")

    def test_an_scp_like_or_ssh_origin_is_clean(self):
        # a false fatal is an outage: the public origin may be written either way
        for url in ("git@github.com:owner/buzai.git", "ssh://git@github.com/owner/buzai.git"):
            with self.subTest(url=url):
                git("-C", str(self.repo), "remote", "set-url", "origin", url)
                self.assertEqual(self.violations(), [])

    def test_a_git_plus_ssh_pushurl_is_a_redirect(self):
        for url in ("git+ssh://git@other.invalid/b.git", "ssh+git://git@other.invalid/b.git"):
            with self.subTest(url=url):
                self.config("remote.origin.pushurl", url)
                self.assert_findings(1, "redirected")

    def test_an_authorization_extraheader_for_github_is_fatal_without_its_value(self):
        self.config("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {CANARY}")
        found = self.assert_findings(1, "http.<url>.extraHeader", "Authorization header")
        self.assertNotIn("https://github.com/", found[0])

    def test_an_unscoped_authorization_extraheader_is_fatal(self):
        self.config("http.extraheader", f"Authorization: bearer {CANARY}")
        self.assert_findings(1, "an http.extraHeader entry")

    def test_an_authorization_extraheader_for_the_origin_host_is_fatal(self):
        self.config("http.https://example.invalid/.extraheader", f"Authorization: x {CANARY}")
        self.assert_findings(1, "http.<url>.extraHeader")

    def test_an_empty_extraheader_cancels_an_earlier_one(self):
        # git's own reset idiom: a false fatal here would be an outage
        found = extra_header_problems(
            [("http.extraheader", f"Authorization: basic {CANARY}"), ("http.extraheader", "")],
            None,
            self.repo,
        )
        self.assertEqual(found, [])
        found = extra_header_problems(
            [("http.extraheader", ""), ("http.extraheader", f"Authorization: basic {CANARY}")],
            None,
            self.repo,
        )
        self.assertEqual(len(found), 1, found)

    def test_a_later_unscoped_empty_does_not_cancel_a_scoped_header(self):
        # git keeps sending the scoped header: the less specific reset is ignored
        git(
            "-C",
            str(self.repo),
            "config",
            "--add",
            "http.https://example.invalid/.extraheader",
            f"Authorization: basic {CANARY}",
        )
        git("-C", str(self.repo), "config", "--add", "http.extraheader", "")
        self.assert_findings(1, "http.<url>.extraHeader")

    def test_a_later_scoped_empty_cancels_an_unscoped_header(self):
        # git sends nothing: the more specific reset clears the list, so no false fatal
        git(
            "-C",
            str(self.repo),
            "config",
            "--add",
            "http.extraheader",
            f"Authorization: basic {CANARY}",
        )
        git(
            "-C", str(self.repo), "config", "--add", "http.https://example.invalid/.extraheader", ""
        )
        git("-C", str(self.repo), "config", "--add", "http.https://github.com/.extraheader", "")
        self.assertEqual(self.violations(), [])

    def test_an_unscoped_header_after_a_scoped_one_is_not_sent(self):
        git("-C", str(self.repo), "remote", "set-url", "origin", "https://github.com/o/b.git")
        git(
            "-C",
            str(self.repo),
            "config",
            "--add",
            "http.https://github.com/.extraheader",
            f"Authorization: basic {CANARY}",
        )
        git(
            "-C",
            str(self.repo),
            "config",
            "--add",
            "http.extraheader",
            f"Authorization: late {CANARY}",
        )
        found = self.assert_findings(1, "http.<url>.extraHeader")
        self.assertNotIn("an http.extraHeader entry", found[0])

    def test_a_whitespace_value_is_a_header_not_a_reset(self):
        found = extra_header_problems(
            [("http.extraheader", f"Authorization: basic {CANARY}"), ("http.extraheader", " ")],
            None,
            self.repo,
        )
        self.assertEqual(len(found), 1, found)

    def test_ports_match_the_way_git_matches_them(self):
        self.assertIsNone(header_scope_match("https://github.com/", "https://github.com:8443/o"))
        self.assertIsNotNone(header_scope_match("https://github.com:443/", "https://github.com/o"))
        self.assertIsNotNone(header_scope_match("https://github.com/", "https://github.com/o"))

    def test_a_malformed_origin_url_does_not_crash_the_header_check(self):
        found = extra_header_problems(
            [("http.extraheader", "X-Trace: on")], None, self.repo, ["https://[::1/x"]
        )
        self.assertEqual(found, [])

    def test_an_unparseable_origin_with_an_auth_header_is_unverified(self):
        # Python refuses this netloc (it changes under NFKC); git still sends to it
        origin = "https://u\uff20@ghe.example.invalid/o"
        found = extra_header_problems(
            [("http.https://ghe.example.invalid/.extraheader", f"Authorization: x {CANARY}")],
            None,
            self.repo,
            [origin],
        )
        self.assertEqual(len(found), 1, found)
        self.assertIn("unverified rather than clean", found[0])
        self.assertNotIn(CANARY, found[0])
        self.assertNotIn("ghe.example.invalid", found[0])

    def test_an_unparseable_scope_with_an_auth_header_is_unverified(self):
        found = extra_header_problems(
            [("http.https://u\uff20@github.com/.extraheader", f"Authorization: x {CANARY}")],
            None,
            self.repo,
            ["https://github.com/o/b.git"],
        )
        self.assertEqual(len(found), 1, found)
        self.assertIn("unverified rather than clean", found[0])
        self.assertNotIn(CANARY, found[0])

    def test_an_extraheader_for_another_service_or_not_auth_is_clean(self):
        self.config("http.https://registry.example.org/.extraheader", f"Authorization: x {CANARY}")
        self.config("http.extraheader", "X-Trace: on")
        self.assertEqual(self.violations(), [])

    def test_no_origin_has_nothing_to_redirect(self):
        git("-C", str(self.repo), "remote", "remove", "origin")
        self.assertEqual(self.violations(), [])

    def test_a_git_that_cannot_answer_is_unverified_not_clean(self):
        for result in (
            GitResult(128, "", "fatal: bad config line 1"),
            GitResult(124, "", "timed out after 0.3s", timed_out=True),
        ):
            with self.subTest(returncode=result.returncode):
                found = self.violations(runner=lambda args, env, timeout, r=result: r)
                self.assertTrue(found)
                self.assertTrue(all("unverified rather than clean" in f for f in found), found)

    def test_a_failing_origin_read_alone_is_still_unverified(self):
        def runner(args, env, timeout):
            if "remote.origin.url" in args:
                return GitResult(128, "", "fatal: cannot read config")
            return real_git(args, env, timeout)

        found = self.violations(runner=runner)
        self.assertEqual(len(found), 1, found)
        self.assertIn("where pushes to origin go", found[0])


class TestNetrc(AccountCredentialCase):
    def plant(self, text: str) -> Path:
        netrc = self.home / ".netrc"
        netrc.write_text(text)
        os.chmod(netrc, 0o600)
        return netrc

    def test_no_netrc_is_clean(self):
        self.assertEqual(self.violations(), [])

    def test_a_github_machine_entry_is_fatal_without_its_password(self):
        self.plant(f"machine github.com login someone password {CANARY}\n")
        self.assert_findings(1, "`machine` entry for github.com")

    def test_the_origin_host_split_across_lines_is_found(self):
        self.plant(f"machine\nexample.invalid\nlogin someone\npassword {CANARY}\n")
        self.assert_findings(1, "`machine` entry for example.invalid")

    def test_an_api_subdomain_is_found(self):
        self.plant(f"machine api.github.com login x password {CANARY}\n")
        self.assert_findings(1, "api.github.com")

    def test_mixed_case_is_found(self):
        self.plant(f"machine GitHub.COM login x password {CANARY}\n")
        self.assert_findings(1, "github.com")

    def test_a_default_entry_is_fatal(self):
        self.plant(f"default login x password {CANARY}\n")
        self.assert_findings(1, "`default` entry")

    def test_other_hosts_are_not_findings(self):
        self.plant(f"machine example.org login x password {CANARY}\nmachine notgithub.com\n")
        self.assertEqual(self.violations(), [])

    def test_a_password_that_reads_machine_is_not_a_host(self):
        self.plant("machine example.org login x password machine\n")
        self.assertEqual(self.violations(), [])

    def test_a_default_entry_sharing_a_line_is_fatal(self):
        self.plant(f"machine example.org login x default login y password {CANARY}\n")
        self.assert_findings(1, "`default` entry")

    def test_a_macdef_body_is_skipped(self):
        self.plant("machine example.org login x\nmacdef init\nmachine github.com\n\n")
        self.assertEqual(self.violations(), [])

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_an_unreadable_netrc_is_unverified(self):
        os.chmod(self.plant("machine example.org\n"), 0o000)
        self.assert_findings(1, "unverified rather than clean")


class TestGhLogin(AccountCredentialCase):
    def plant(self, text: str, base: Path | None = None) -> Path:
        hosts = (base or self.home / ".config" / "gh") / "hosts.yml"
        hosts.parent.mkdir(parents=True, exist_ok=True)
        hosts.write_text(text)
        return hosts

    def logged_in(self, host: str = "github.com") -> str:
        return f"{host}:\n    oauth_token: {CANARY}\n    user: someone\n    git_protocol: https\n"

    def test_no_hosts_file_is_clean(self):
        self.assertEqual(self.violations(), [])

    def test_a_github_login_is_fatal_without_its_token(self):
        self.plant(self.logged_in())
        self.assert_findings(1, "gh CLI is logged in to github.com", "gh auth logout")

    def test_a_quoted_key_is_found(self):
        self.plant(self.logged_in('"github.com"'))
        self.assert_findings(1, "github.com")

    def test_a_nested_key_alone_is_not_a_login(self):
        self.plant("other.example:\n    github.com: nope\n")
        self.assertEqual(self.violations(), [])

    def test_gh_config_dir_moves_the_file(self):
        self.environ["GH_CONFIG_DIR"] = str(self.root / "ghdir")
        self.plant(self.logged_in(), self.root / "ghdir")
        self.assert_findings(1, str(self.root / "ghdir"))

    def test_xdg_config_home_moves_the_file(self):
        self.environ["XDG_CONFIG_HOME"] = str(self.root / "xdg")
        self.plant(self.logged_in(), self.root / "xdg" / "gh")
        self.assert_findings(1, str(self.root / "xdg"))
        self.plant(self.logged_in())  # the default location is no longer read
        self.assert_findings(1, str(self.root / "xdg"))

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_an_unreadable_hosts_file_is_unverified(self):
        os.chmod(self.plant(self.logged_in()), 0o000)
        self.assert_findings(1, "unverified rather than clean")

    @unittest.skipIf(os.geteuid() == 0, "root searches a 000 directory")
    def test_an_unsearchable_config_dir_is_unverified_not_a_crash(self):
        hosts = self.plant(self.logged_in())
        os.chmod(hosts.parent, 0o000)
        self.addCleanup(os.chmod, hosts.parent, 0o755)
        self.assert_findings(1, "unverified rather than clean")


class TestTokenEnvironment(AccountCredentialCase):
    def test_each_token_variable_is_a_finding_by_name_only(self):
        for var in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN"):
            with self.subTest(var=var):
                self.environ.clear()
                self.environ[var] = CANARY
                self.assert_findings(1, f"{var} is set")

    def test_two_tokens_are_two_findings(self):
        self.environ.update(GH_TOKEN=CANARY, GITHUB_TOKEN=CANARY)
        self.assert_findings(2, "GH_TOKEN", "GITHUB_TOKEN")

    def test_an_empty_token_is_not_a_finding(self):
        self.environ["GH_TOKEN"] = ""
        self.assertEqual(self.violations(), [])

    def test_git_askpass_is_a_finding_without_its_value(self):
        self.environ["GIT_ASKPASS"] = f"/opt/{CANARY}"
        self.assert_findings(1, "GIT_ASKPASS is set")

    def test_ssh_askpass_is_not_checked(self):
        self.environ["SSH_ASKPASS"] = "/usr/lib/ssh/x11-ssh-askpass"
        self.assertEqual(self.violations(), [])


class TestAccountCredentialsComposition(AssessCompositionCase):
    """Each route through `main()` -> `assess()` -> `report()`: fatal, exit 1."""

    def assert_blocks_without_canary(self, needle: str) -> None:
        self.assert_only_fatal(needle)
        _, out, err = self.run_main()
        self.assertNotIn(CANARY, out + err)

    def test_a_token_in_the_origin_url_reaches_the_verdict(self):
        git("-C", str(self.checkout), "remote", "set-url", "origin", token_url())
        self.assert_blocks_without_canary("remote.origin.url embeds a credential")

    def test_a_push_redirect_reaches_the_verdict(self):
        git(
            "-C",
            str(self.checkout),
            "config",
            "remote.origin.pushurl",
            "ssh://git@other.invalid/b.git",
        )
        self.assert_blocks_without_canary("redirected")

    def test_core_askpass_reaches_the_verdict(self):
        git("-C", str(self.checkout), "config", "core.askPass", f"/opt/{CANARY}")
        self.assert_blocks_without_canary("core.askPass")

    def test_a_netrc_entry_reaches_the_verdict(self):
        (self.home / ".netrc").write_text(f"machine github.com login x password {CANARY}\n")
        self.assert_blocks_without_canary("`machine` entry for github.com")

    def test_a_gh_login_reaches_the_verdict(self):
        hosts = self.home / ".config" / "gh" / "hosts.yml"
        hosts.parent.mkdir(parents=True)
        hosts.write_text(f"github.com:\n    oauth_token: {CANARY}\n")
        self.assert_blocks_without_canary("gh CLI is logged in")

    def test_a_token_in_the_environment_reaches_the_verdict(self):
        self.environ["GH_TOKEN"] = CANARY
        self.assert_blocks_without_canary("GH_TOKEN is set")

    def test_every_route_at_once_is_reported_and_no_value_is_printed(self):
        git("-C", str(self.checkout), "remote", "set-url", "origin", token_url())
        git("-C", str(self.checkout), "config", "remote.origin.pushurl", token_url(path="p.git"))
        git("-C", str(self.checkout), "remote", "add", "fork", token_url(path="f.git"))
        git("-C", str(self.checkout), "config", "core.askPass", f"/opt/{CANARY}")
        (self.home / ".netrc").write_text(f"machine github.com login x password {CANARY}\n")
        hosts = self.home / ".config" / "gh" / "hosts.yml"
        hosts.parent.mkdir(parents=True)
        hosts.write_text(f"github.com:\n    oauth_token: {CANARY}\n")
        self.environ.update(GH_TOKEN=CANARY, GIT_ASKPASS=f"/opt/{CANARY}")
        findings = self.findings()
        # origin url, origin pushurl, fork url, redirect, askPass, netrc, gh, GH_TOKEN,
        # GIT_ASKPASS
        self.assertEqual(len(findings.fatal), 9, findings.fatal)
        code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertNotIn(CANARY, out + err)


class TestUntrackedFilesWarning(AssessCompositionCase):
    def test_an_untracked_scratch_file_warns_by_name_and_does_not_block(self):
        (self.checkout / "scratch-notes.txt").write_text("draft\n")
        findings = self.findings()
        self.assertEqual(findings.fatal, ())
        warns = [w for w in findings.warnings if "untracked file(s)" in w]
        self.assertEqual(len(warns), 1, findings.warnings)
        self.assertIn("scratch-notes.txt", warns[0])
        code, _, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("secrets-preflight WARN:", err)

    def test_an_ignored_file_is_not_listed(self):
        (self.checkout / ".gitignore").write_text("*.log\n")
        commit_all(self.checkout, "ignore logs")
        (self.checkout / "run.log").write_text("noise\n")
        self.assertFalse(any("untracked" in w for w in self.findings().warnings))

    def test_many_files_list_five_and_a_count(self):
        for i in range(7):
            (self.checkout / f"stray-{i}.txt").write_text("x\n")
        warns = [w for w in self.findings().warnings if "untracked" in w]
        self.assertEqual(len(warns), 1, warns)
        self.assertIn("7 untracked file(s)", warns[0])
        self.assertIn("and 2 more", warns[0])
        self.assertNotIn("stray-6.txt", warns[0])

    def test_an_untracked_directory_is_one_entry(self):
        scratch = self.checkout / "scratch"
        scratch.mkdir()
        for i in range(3):
            (scratch / f"part-{i}.txt").write_text("x\n")
        (self.checkout / "empty-dir").mkdir()
        warns = [w for w in self.findings().warnings if "untracked" in w]
        self.assertEqual(len(warns), 1, warns)
        self.assertIn("1 untracked file(s)", warns[0])
        self.assertIn("scratch/", warns[0])
        self.assertNotIn("empty-dir", warns[0])

    def test_a_listing_failure_warns_and_does_not_block(self):
        def runner(args, env, timeout):
            if "--others" in args:
                return GitResult(128, "", "fatal: index file corrupt")
            return real_git(args, env, timeout)

        code, out, err = self.run_main(runner=runner)
        self.assertEqual(code, 0, err)
        self.assertIn("cannot list untracked files", err)

    def test_a_listing_that_raises_still_does_not_block(self):
        def runner(args, env, timeout):
            if "--others" in args:
                raise RuntimeError("the lister blew up")
            return real_git(args, env, timeout)

        code, _, err = self.run_main(runner=runner)
        self.assertEqual(code, 0, err)
        self.assertIn("RuntimeError", err)


class TestContainment(AssessCompositionCase):
    """#64: passwordless sudo blocks start; readable credential files warn."""

    def test_passwordless_sudo_blocks_start(self):
        """PLANT: the probe seam reports passwordless sudo."""
        findings = self.findings(sudo_probe=lambda: True)
        self.assertEqual(len(findings.fatal), 1, findings.fatal)
        self.assertIn("passwordless sudo", findings.fatal[0])
        code, _, err = self.run_main(sudo_probe=lambda: True)
        self.assertEqual(code, 1)
        self.assertIn("secrets-preflight FAIL: this account has passwordless sudo", err)

    def plant(self, rel, mode=0o600):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret")
        os.chmod(path, mode)
        return path

    def test_readable_credentials_warn_and_never_block_start(self):
        self.plant(".config/gcloud/application_default_credentials.json")
        self.plant("org/.secrets/my-service-account-1234.json")
        self.plant(".ssh/id_ed25519")
        self.plant(".config/rclone/rclone.conf")
        findings = self.findings()
        self.assertEqual(findings.fatal, ())
        reach = [w for w in findings.warnings if "credential file(s)" in w]
        self.assertEqual(len(reach), 1, findings.warnings)
        for shown in (
            "~/.config/gcloud/application_default_credentials.json",
            "~/org/.secrets/my-service-account-1234.json",
            "~/.ssh/id_ed25519",
            "~/.config/rclone/rclone.conf",
        ):
            self.assertIn(shown, reach[0])
        code, _, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("CREDENTIAL-BROKER", err)

    def test_what_the_deployment_needs_is_not_flagged(self):
        (self.secrets / "sheets.env").write_text("TOKEN=x\n")
        os.chmod(self.secrets / "sheets.env", 0o600)
        self.hub_key.write_text("key")
        os.chmod(self.hub_key, 0o600)
        self.plant(".ssh/id_ed25519.pub")
        self.plant("notes/app.env.example")
        self.plant(".claude/other-credentials.json")
        self.plant(".cache/tool/token.json")
        unreadable = self.plant("locked/client_secret.json", mode=0o000)
        try:
            findings = self.findings()
        finally:
            os.chmod(unreadable, 0o600)
        self.assertFalse(
            [w for w in findings.warnings if "credential file(s)" in w], findings.warnings
        )

    def test_a_scan_that_fails_degrades_to_a_warning(self):
        with mock.patch(
            "scripts.secrets_preflight.readable_credentials", side_effect=OSError("boom")
        ):
            findings = self.findings()
        self.assertEqual(findings.fatal, ())
        self.assertTrue(any("couldn't scan" in w for w in findings.warnings))


if __name__ == "__main__":
    unittest.main()
