"""`make update` (scripts/update.sh): pull main, test, refresh hooks, restart, wait for LIVE.

Each case runs the real script against a throwaway clone of a throwaway origin, with a
stub `make` (the MAKE seam) that records its targets and fails the ones a case names.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "update.sh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


class TestUpdate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), **GIT_ENV}
        self.origin = root / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=root)
        self.seed = root / "seed"
        self.git("clone", "-q", str(self.origin), str(self.seed), cwd=root)
        self.commit(self.seed, "a.txt", "one")
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.seed)
        self.work = root / "work"
        self.git("clone", "-q", str(self.origin), str(self.work), cwd=root)
        self.calls = root / "make-calls"
        self.fail_targets = root / "fail-targets"
        self.fail_targets.write_text("")
        stub = root / "make"
        stub.write_text(
            "#!/bin/sh\n"
            'for a in "$@"; do case "$a" in -*) ;; *) t="$a" ;; esac; done\n'
            f'echo "$t" >> "{self.calls}"\n'
            f'grep -qx "$t" "{self.fail_targets}" && {{ echo "boom in $t"; exit 2; }}\n'
            '[ "$t" = test ] && echo "Ran 3 tests in 0.1s"\n'
            "exit 0\n"
        )
        stub.chmod(0o755)
        self.env["MAKE"] = str(stub)
        self.env["BUZAI_LIVENESS_TRIES"] = "1"

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args, cwd):
        subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True)

    def commit(self, repo, name, text):
        (repo / name).write_text(text)
        self.git("add", name, cwd=repo)
        self.git("commit", "-q", "-m", f"change {name}", cwd=repo)

    def upstream_change(self):
        self.commit(self.seed, "b.txt", "two")
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.seed)

    def install_unit(self):
        unit = self.home / ".config/systemd/user/claude-remote.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Unit]\n")

    def run_update(self):
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.work,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def made(self):
        return self.calls.read_text().split() if self.calls.exists() else []

    def test_pulls_tests_installs_restarts_and_waits_for_live(self):
        self.install_unit()
        self.upstream_change()
        res = self.run_update()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.work / "b.txt").exists())
        self.assertEqual(self.made(), ["test", "trust-install", "service-restart", "liveness"])
        self.assertIn("1 new commit", res.stdout)
        self.assertIn("3 tests passed", res.stdout)
        self.assertIn("LIVE", res.stdout)

    def test_already_up_to_date_restarts_nothing(self):
        res = self.run_update()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("already up to date", res.stdout)
        self.assertEqual(self.made(), [])

    def test_a_failing_suite_stops_before_the_restart_and_says_how_to_go_back(self):
        self.install_unit()
        self.upstream_change()
        self.fail_targets.write_text("test\n")
        res = self.run_update()
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.made(), ["test"])
        self.assertIn("boom in test", res.stdout)
        self.assertIn("git reset --hard", res.stderr)
        self.assertIn("NOT restarted", res.stderr)

    def test_local_edits_to_tracked_files_refuse_before_pulling(self):
        self.upstream_change()
        (self.work / "a.txt").write_text("edited")
        res = self.run_update()
        self.assertEqual(res.returncode, 1)
        self.assertIn("local changes", res.stderr)
        self.assertFalse((self.work / "b.txt").exists())
        self.assertEqual(self.made(), [])

    def test_untracked_local_state_is_left_alone(self):
        self.upstream_change()
        local = self.work / "policy.local.toml"
        local.write_text("mine")
        res = self.run_update()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(local.read_text(), "mine")

    def test_another_branch_refuses(self):
        self.git("switch", "-q", "-c", "feature", cwd=self.work)
        res = self.run_update()
        self.assertEqual(res.returncode, 1)
        self.assertIn("not 'main'", res.stderr)

    def test_no_unit_skips_the_restart(self):
        self.upstream_change()
        res = self.run_update()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.made(), ["test", "trust-install"])
        self.assertIn("no service installed", res.stdout)

    def test_not_live_after_the_restart_fails_with_what_to_check(self):
        self.install_unit()
        self.upstream_change()
        self.fail_targets.write_text("liveness\n")
        res = self.run_update()
        self.assertEqual(res.returncode, 1)
        self.assertIn("make service-status", res.stderr)

    def test_the_makefile_wires_it(self):
        text = (SCRIPT.parents[1] / "Makefile").read_text()
        self.assertIn("update: ##", text)
        self.assertIn("bash scripts/update.sh", text)


if __name__ == "__main__":
    unittest.main()
