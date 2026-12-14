"""An owner who has just seen LIVE is told what to type next, and the guide holds up.

Issue #44. Setup used to end at LIVE with nothing to say to the assistant. Now setup's
closing message names first prompts and docs/GETTING-STARTED.md, QUICKSTART §3 and the
README link the guide, and the guide's own claims stay consistent with the shipped
config: its links resolve, its tuning example parses and promotes only read-only tools,
and it never recommends the "don't ask again" answer that bypasses the gate.

Whether each prompt's "You should see" matches a real instance is an operator check; no
test here can stand in for it.
"""

import re
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GUIDE = REPO_ROOT / "docs" / "GETTING-STARTED.md"
INSTALL_SH = REPO_ROOT / "install.sh"
QUICKSTART = REPO_ROOT / "docs" / "QUICKSTART.md"
README = REPO_ROOT / "README.md"
CONNECTOR_LEGS = REPO_ROOT / "trust" / "config" / "connector-legs.toml"
POLICY = REPO_ROOT / "trust" / "config" / "policy.toml"

LINK = re.compile(r"\]\(([^)\s]+)\)")
CALENDAR = "mcp__claude_ai_Google_Calendar__"


def closing_message() -> str:
    """The step-9 success branch of install.sh: what the owner reads right after LIVE."""
    text = INSTALL_SH.read_text()
    start = text.index("if make liveness; then")
    end = text.index("  else", start)
    return text[start:end]


def section(text: str, heading_prefix: str) -> str:
    """The body of the `## <heading_prefix>…` section, up to the next `## ` heading."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"## {heading_prefix}"))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end])


def github_anchor(heading: str) -> str:
    """GitHub's heading slug: lowercase, punctuation dropped, spaces to hyphens."""
    slug = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return slug.replace(" ", "-")


class TestSetupPointsAtTheGuide(unittest.TestCase):
    def setUp(self):
        self.message = closing_message()
        self.guide = GUIDE.read_text()

    def test_the_guide_exists(self):
        self.assertTrue(GUIDE.is_file())

    def test_it_names_the_guide(self):
        self.assertIn("docs/GETTING-STARTED.md", self.message)

    def test_it_names_prompts_the_guide_walks_through(self):
        prompts = ["What's on my calendar today?", "What changed?"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.assertIn(prompt, self.message)
                self.assertIn(prompt, self.guide)

    def test_it_keeps_the_smoke_line(self):
        self.assertIn("cd $(checkout_display) && make smoke", self.message)

    def test_it_says_how_to_answer_the_approval_prompt(self):
        self.assertIn("'Allow once', never", self.message)


class TestTheGuideIsLinked(unittest.TestCase):
    def test_quickstart_attach_step_links_it(self):
        attach = section(QUICKSTART.read_text(), "3. First use: attach")
        self.assertIn("](GETTING-STARTED.md)", attach)

    def test_readme_links_it(self):
        self.assertIn("](docs/GETTING-STARTED.md)", README.read_text())


class TestTheGuideHoldsUp(unittest.TestCase):
    def setUp(self):
        self.text = GUIDE.read_text()

    def test_every_relative_link_resolves(self):
        for target in LINK.findall(self.text):
            if target.startswith(("http://", "https://")):
                continue
            path, _, anchor = target.partition("#")
            with self.subTest(link=target):
                resolved = (GUIDE.parent / path).resolve()
                self.assertTrue(resolved.is_file(), f"{target} does not resolve")
                if anchor:
                    headings = [
                        github_anchor(line.lstrip("#"))
                        for line in resolved.read_text().splitlines()
                        if line.startswith("#")
                    ]
                    self.assertIn(anchor, headings)

    def test_it_points_onward(self):
        where_next = section(self.text, "7. Where next")
        for doc in ("TRY-IT.md", "TUNING.md", "TROUBLESHOOTING.md", "SMOKE-TEST.md"):
            with self.subTest(doc=doc):
                self.assertIn(f"]({doc})", where_next)

    def test_every_step_says_what_you_should_see(self):
        steps = re.findall(r"^## \d\. ", self.text, re.MULTILINE)
        self.assertGreaterEqual(len(steps), 6)
        for number in range(1, 7):
            with self.subTest(step=number):
                body = section(self.text, f"{number}. ")
                self.assertIn("You should see", body)

    def test_it_answers_the_prompt_without_bypassing_the_gate(self):
        approval = section(self.text, "2. ")
        self.assertIn("Allow once", approval)
        self.assertIn("don't ask", approval)
        self.assertIn("bypasses the", approval)


class TestTheTuningExample(unittest.TestCase):
    """The guide's policy.local.toml must parse and promote only read-only tools."""

    def setUp(self):
        text = GUIDE.read_text()
        block = re.search(r"```toml\n(.*?)```", text, re.DOTALL)
        self.assertIsNotNone(block, "the guide carries no toml example")
        self.example = tomllib.loads(block.group(1))
        self.legs = tomllib.loads(CONNECTOR_LEGS.read_text())
        self.policy = tomllib.loads(POLICY.read_text())

    def mapped(self) -> dict[str, str]:
        return self.example["classes_of"]

    def test_it_promotes_one_class(self):
        self.assertEqual(set(self.mapped().values()), {"calendar_read"})
        self.assertIn(self.example["classes"]["calendar_read"], {"auto", "notify"})

    def test_it_names_the_read_only_calendar_tools(self):
        names = {tool.removeprefix(CALENDAR) for tool in self.mapped()}
        self.assertEqual(
            names, {"list_events", "list_calendars", "get_event", "search_events", "suggest_time"}
        )

    def test_no_mapped_tool_sends(self):
        senders = {
            rule["match"] for rule in self.legs["rule"] if "external_send" in rule.get("legs", [])
        }
        for tool in self.mapped():
            with self.subTest(tool=tool):
                self.assertNotIn(tool, senders)
                self.assertTrue(tool.startswith(CALENDAR))

    def test_no_mapped_tool_was_hard_gated(self):
        shipped = self.policy.get("classes_of", {})
        for tool in self.mapped():
            with self.subTest(tool=tool):
                self.assertNotIn(tool, shipped)

    def test_the_wildcard_still_classifies_them(self):
        # A promotion only takes effect for a mapped tool; the calendar wildcard is it.
        self.assertIn(f"{CALENDAR}*", {rule["match"] for rule in self.legs["rule"]})


if __name__ == "__main__":
    unittest.main()
