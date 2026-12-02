#!/usr/bin/env python3
"""Focused test: install-cto-agy.py exposes recall to agy without touching the role file."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("install-cto-agy.py")


class InstallRecallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        recall = self.home / ".agents" / "skills" / "recall"
        recall.mkdir(parents=True)
        (recall / "SKILL.md").write_text("---\nname: recall\n---\n")
        (self.home / ".claude" / "skills").mkdir(parents=True)
        (self.home / ".claude" / "skills" / "recall").symlink_to(recall)
        self.ws = self.root / "ws"
        self.ws.mkdir(mode=0o700)

    def run_installer(self):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.ws)], env={**os.environ, "HOME": str(self.home)},
                              capture_output=True, text=True)

    def test_links_skill_and_appends_section_once_to_existing_role(self):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("not present yet", first.stdout)
        link = self.ws / ".agents" / "skills" / "recall"
        self.assertTrue((link / "SKILL.md").is_file())
        self.assertFalse((self.ws / "AGENTS.md").exists())  # never created here
        (self.ws / "AGENTS.md").write_text("# Role\n")
        for _ in range(2):
            self.assertEqual(self.run_installer().returncode, 0)
        text = (self.ws / "AGENTS.md").read_text()
        self.assertTrue(text.startswith("# Role\n"))
        self.assertEqual(text.count("mop-cto-recall:begin"), 1)
        self.assertIn("--no-index", text)
        self.assertIn("claude|codex|agy", text)

    def test_refuses_to_replace_a_real_skill_directory(self):
        (self.ws / ".agents" / "skills" / "recall").mkdir(parents=True)
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing to replace", result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
