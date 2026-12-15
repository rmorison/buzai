"""#83: the safe-operations skill is tracked, loadable, and true to what the gate does."""

import re
import subprocess
import unittest
from pathlib import Path

from trust.bash_read import read_only

REPO_ROOT = Path(__file__).resolve().parents[2]
REL = ".claude/skills/safe-operations/SKILL.md"


class TestTheSkill(unittest.TestCase):
    def setUp(self):
        self.text = (REPO_ROOT / REL).read_text()
        self.blocks = [
            [line.strip() for line in block.strip().splitlines()]
            for block in re.findall(r"```bash\n(.*?)```", self.text, re.S)
        ]

    def test_it_is_not_gitignored(self):
        res = subprocess.run(["git", "check-ignore", "-q", "--no-index", REL], cwd=REPO_ROOT)
        self.assertEqual(res.returncode, 1)

    def test_frontmatter_names_it_after_its_directory(self):
        head = self.text.split("---")[1]
        self.assertIn("name: safe-operations", head)
        description = re.search(r"^description: (.+)$", head, re.M).group(1)
        self.assertLessEqual(len(description), 1024)

    def test_the_commands_it_says_run_unasked_do(self):
        self.assertGreaterEqual(len(self.blocks[0]), 5)
        for command in self.blocks[0]:
            self.assertTrue(read_only(command, "/srv/ws", "/srv/ws"), command)

    def test_the_fetch_it_says_asks_does(self):
        self.assertEqual(self.blocks[1], ["git fetch origin main"])
        self.assertIsNone(read_only("git fetch origin main", "/srv/ws", "/srv/ws"))

    def test_the_files_it_points_at_exist(self):
        for path in set(re.findall(r"`(docs/[\w-]+\.md)`", self.text)):
            self.assertTrue((REPO_ROOT / path).exists(), path)

    def test_claude_md_points_at_it(self):
        self.assertIn("safe-operations", (REPO_ROOT / "CLAUDE.md").read_text())


if __name__ == "__main__":
    unittest.main()
