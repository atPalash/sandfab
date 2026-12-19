"""Exercise the setup wizard with a temporary home and offline command stubs."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WIZARD = Path(__file__).resolve().parents[1] / "tools" / "fuw.py"


class WizardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.log = self.home / "commands"
        self.log.touch()

    def stub(self, name, body=""):
        path = self.bin / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "$HOME/commands"\n{body}\n')
        path.chmod(0o755)

    def wizard(self, *args, answers=""):
        return subprocess.run(
            [sys.executable, str(WIZARD), *args],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": str(self.bin)},
            input=answers,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def test_codex_install_skills_and_device_login(self):
        self.stub("npm", '''/bin/cp "$HOME/bin/fake-codex" "$HOME/.local/bin/codex"''')
        self.stub("fake-codex")
        self.stub("curl")
        self.stub("bash")
        result = self.wizard(answers="y\n" + "\n" * 5 + "y\ny\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.log.read_text()
        self.assertIn("@openai/codex", commands)
        self.assertIn("fake-codex --version", commands)
        self.assertIn("--only codex", commands)
        self.assertNotIn("--only copilot", commands)
        self.assertIn("fake-codex login --device-auth", commands)

    def test_existing_client_skips_download_and_login(self):
        self.stub("codex")
        result = self.wizard("--install", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text(), "")

    def test_install_failure_continues_and_excludes_failed_provider(self):
        self.stub("npm", "exit 1")
        self.stub("copilot")
        self.stub("curl")
        self.stub("bash")
        result = self.wizard("--install", "codex", "copilot", "--caveman")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--only copilot", self.log.read_text())
        self.assertNotIn("--only codex", self.log.read_text())
        self.assertIn("Setup incomplete", result.stdout)

    def test_skip_all(self):
        result = self.wizard(answers="\n" * 6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text(), "")

    def test_local_pcs_checkout_is_opt_in(self):
        self.stub("copilot")
        self.stub("bash")
        script = self.home / "work/pcs-ai-engineering/scripts/assemble-copilot.sh"
        script.parent.mkdir(parents=True)
        script.touch()
        result = self.wizard(answers="\n" * 6 + "y\n\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "assemble-copilot.sh --product-line premium-monitoring",
            self.log.read_text(),
        )
