import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_fuw():
    spec = importlib.util.spec_from_file_location(
        "fuw", REPO_ROOT / "fuw.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fuw = _load_fuw()

CLIENTS = ("copilot", "kiro-cli", "claude", "glab", "gh")


class WizardRun:
    def __init__(self, exit_code, output, calls, prompts):
        self.exit_code = exit_code
        self.output = output
        self.calls = calls
        self.prompts = prompts

    def has_call(self, *expected):
        return list(expected) in self.calls

    def flat_calls(self):
        return [arg for call in self.calls for arg in call]


class FirstUseWizardTest(unittest.TestCase):
    def run_wizard(self, home, answers=(), fail=None, stdout_for=None):
        prompts = []
        calls = []

        def fake_input(prompt=""):
            prompts.append(prompt)
            for needle, answer in answers:
                if needle in prompt:
                    return "y" if answer else "n"
            return "n"

        def fake_run(command, *args, **kwargs):
            command = [str(part) for part in command]
            calls.append(command)
            failed = fail(command) if fail else False
            stdout = stdout_for(command) if stdout_for else ""
            return SimpleNamespace(returncode=1 if failed else 0, stdout=stdout)

        output = io.StringIO()
        with mock.patch.object(fuw, "HOME", home), \
                mock.patch.object(
                    fuw.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(
                    fuw.shutil, "which",
                    side_effect=lambda name, *a, **k: f"/fake/bin/{name}"), \
                mock.patch.object(
                    fuw.getpass, "getpass", return_value="token123"), \
                mock.patch("builtins.input", side_effect=fake_input), \
                contextlib.redirect_stdout(output):
            exit_code = fuw.main()
        return WizardRun(exit_code, output.getvalue(), calls, prompts)

    def make_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / ".local" / "bin").mkdir(parents=True)
        return home

    @staticmethod
    def preinstall(home, *names):
        for name in names:
            binary = home / ".local" / "bin" / name
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)

    @staticmethod
    def write_file(path, content="user edit\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def caveman_installer_call(self, run):
        for call in run.calls:
            if call and call[0] == "bash" and "--non-interactive" in call:
                return call
        return None

    def test_missing_tool_installs_before_login_at_pinned_version(self):
        home = self.make_home()
        run = self.run_wizard(home, answers=(
            ("Install Claude Code?", True),
            ("Log in to Claude Code?", True),
        ))

        npm_install = [
            "npm", "install", "-g", "--prefix", str(home / ".local"),
            "@anthropic-ai/claude-code@2.1.337",
        ]
        self.assertIn(npm_install, run.calls)
        self.assertLess(
            run.calls.index(npm_install), run.calls.index(["claude"]))
        self.assertNotIn(
            "@github/copilot", run.flat_calls(),
            "declining the install prompt must not install Copilot")

    def test_installed_tool_skips_install_and_still_asks_login(self):
        home = self.make_home()
        self.preinstall(home, "copilot")
        run = self.run_wizard(home, answers=(
            ("Log in to GitHub Copilot?", True),
        ))

        joined = run.flat_calls()
        self.assertNotIn("@github/copilot", joined)
        self.assertTrue(any(
            "Log in to GitHub Copilot?" in prompt for prompt in run.prompts))
        self.assertIn(["copilot", "login", "--device-code"], run.calls)

    def test_failed_install_skips_login_continues_and_summarizes(self):
        home = self.make_home()

        def fail(command):
            return command[0] == "npm" and "@github/copilot" in command

        run = self.run_wizard(home, answers=(
            ("Install GitHub Copilot?", True),
            ("Log in to GitHub Copilot?", True),
            ("Install Kiro?", True),
            ("Log in to Kiro?", True),
        ), fail=fail)

        self.assertEqual(run.exit_code, 1)
        self.assertIn("GitHub Copilot", run.output)
        self.assertIn("fail", run.output.lower())
        self.assertNotIn(
            ["copilot", "login", "--device-code"], run.calls)
        self.assertFalse(any(
            "Log in to GitHub Copilot?" in prompt for prompt in run.prompts))
        self.assertIn(["kiro-cli", "login"], run.calls,
                      "later tools must still be processed")

    def test_copilot_and_kiro_install_into_local_prefix(self):
        home = self.make_home()
        run = self.run_wizard(home, answers=(
            ("Install GitHub Copilot?", True),
            ("Install Kiro?", True),
        ))

        self.assertIn([
            "npm", "install", "-g", "--prefix", str(home / ".local"),
            "@github/copilot",
        ], run.calls)
        kiro_calls = [call for call in run.calls
                      if any("cli.kiro.dev/install" in arg for arg in call)]
        self.assertTrue(kiro_calls, "Kiro installer must be invoked")

    def test_skill_packs_skipped_with_explanation_when_no_client(self):
        home = self.make_home()
        run = self.run_wizard(home)

        self.assertIsNone(self.caveman_installer_call(run))
        self.assertIn("Caveman", run.output)
        self.assertIn("Matt Pocock", run.output)
        self.assertFalse(any(
            call[:2] == ["copilot", "plugin"] for call in run.calls))

    def test_caveman_installs_only_for_installed_clients_missing_it(self):
        home = self.make_home()
        self.preinstall(home, "copilot", "claude")
        copilot_marker = self.write_file(home / ".copilot" / "caveman" / "SKILL.md")
        run = self.run_wizard(home, answers=(
            ("Caveman", True),
        ))

        installer = self.caveman_installer_call(run)
        self.assertIsNotNone(installer)
        self.assertIn("claude", installer)
        only = [installer[i + 1] for i, arg in enumerate(installer)
                if arg == "--only"]
        self.assertEqual(only, ["claude"])
        self.assertEqual(copilot_marker.read_text(), "user edit\n")

    def test_caveman_rerun_never_overwrites_installed_skill_packs(self):
        home = self.make_home()
        self.preinstall(home, "copilot", "claude")
        markers = [
            self.write_file(home / ".copilot" / "caveman" / "SKILL.md"),
            self.write_file(
                home / ".claude" / "skills" / "caveman" / "SKILL.md"),
        ]
        self.write_file(
            home / ".copilot" / "installed-plugins" / "mattpocock"
            / "mattpocock-skills" / "SKILL.md")

        run = self.run_wizard(home, answers=(
            ("Caveman", True),
            ("Matt Pocock", True),
        ))

        self.assertIsNone(self.caveman_installer_call(run))
        self.assertFalse(any(
            "Install Caveman" in prompt for prompt in run.prompts))
        self.assertFalse(any(
            call[:2] == ["copilot", "plugin"] for call in run.calls))
        for marker in markers:
            self.assertEqual(marker.read_text(), "user edit\n")

    def test_caveman_rerun_recognizes_plugin_and_agents_locations(self):
        # Live v5.1.0 installer: Claude lands in the plugin cache, Copilot
        # skills land under ~/.agents (verified in a temp HOME).
        home = self.make_home()
        self.preinstall(home, "copilot", "claude")
        self.write_file(
            home / ".agents" / "skills" / "caveman" / "SKILL.md")
        self.write_file(
            home / ".claude" / "plugins" / "cache" / "caveman" / "caveman"
            / "5.1.0" / "skills" / "caveman" / "SKILL.md")

        run = self.run_wizard(home, answers=(
            ("Caveman", True),
        ))

        self.assertIsNone(self.caveman_installer_call(run))
        self.assertFalse(any(
            "Install Caveman" in prompt for prompt in run.prompts))

    def test_mattpocock_installs_via_copilot_plugin_system(self):
        home = self.make_home()
        self.preinstall(home, "copilot")
        run = self.run_wizard(home, answers=(
            ("Matt Pocock", True),
        ))

        add_marketplace = [
            "copilot", "plugin", "marketplace", "add", "mattpocock/skills"]
        install_plugin = [
            "copilot", "plugin", "install", "mattpocock-skills@mattpocock"]
        self.assertIn(add_marketplace, run.calls)
        self.assertIn(install_plugin, run.calls)
        self.assertLess(run.calls.index(add_marketplace),
                        run.calls.index(install_plugin))

    def test_mattpocock_rerun_tolerates_registered_marketplace(self):
        home = self.make_home()
        self.preinstall(home, "copilot")

        def fail(command):
            return command[:4] == ["copilot", "plugin", "marketplace", "add"]

        run = self.run_wizard(home, answers=(
            ("Matt Pocock", True),
        ), fail=fail)

        self.assertIn([
            "copilot", "plugin", "install", "mattpocock-skills@mattpocock",
        ], run.calls)
        self.assertEqual(run.exit_code, 0)

    def test_forge_tools_install_user_locally_and_configure_git(self):
        home = self.make_home()
        run = self.run_wizard(home, answers=(
            ("Install GitLab?", True),
            ("Install GitHub CLI?", True),
        ))

        joined = run.flat_calls()
        self.assertTrue(any(
            "glab_1.58.0_linux_amd64.tar.gz" in arg for arg in joined))
        self.assertTrue(any(
            "gh_2.80.0_linux_amd64.tar.gz" in arg for arg in joined))
        self.assertNotIn("sudo", joined)
        self.assertNotIn("dpkg", joined)
        self.assertTrue(any(
            arg == "!glab auth git-credential" for arg in joined))
        self.assertTrue(any(
            arg == "!gh auth git-credential" for arg in joined))
        self.assertTrue(any(
            call[:2] == ["glab", "config"] and "git_protocol" in call
            for call in run.calls))

    def test_git_helpers_reapplied_for_already_installed_forge_tool(self):
        home = self.make_home()
        self.preinstall(home, "gh")
        run = self.run_wizard(home)

        self.assertTrue(any(
            arg == "!gh auth git-credential" for arg in run.flat_calls()))
        self.assertFalse(any(
            "/gh_" in arg or "gh_2.80.0" in arg
            for arg in run.flat_calls()))

    def test_git_helper_not_duplicated_on_rerun(self):
        home = self.make_home()
        self.preinstall(home, "gh")

        def stdout_for(command):
            if "--get-all" in command:
                return "!gh auth git-credential\n"
            return ""

        run = self.run_wizard(home, stdout_for=stdout_for)

        self.assertFalse(any(
            "--add" in call and "!gh auth git-credential" in call
            for call in run.calls))


class DeploymentTest(unittest.TestCase):
    def test_dockerfile_keeps_node_without_user_tools(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text()

        self.assertIn("deb.nodesource.com/setup_22.x", dockerfile)
        self.assertIn("nodejs", dockerfile)
        self.assertIn("/home/sandfab/.local/bin", dockerfile)
        for baked in ("@github/copilot", "@anthropic-ai/claude-code",
                      "CAVEMAN_VERSION", "GLAB_VERSION", "GH_VERSION",
                      "dpkg -i", "cli.kiro.dev/install"):
            self.assertNotIn(baked, dockerfile)

    def test_tools_volume_mounted_in_both_launch_paths(self):
        compose = (REPO_ROOT / "compose.yaml").read_text()
        script = (REPO_ROOT / "sandfab.sh").read_text()

        self.assertIn("sandfab-tools:/home/sandfab/.local", compose)
        self.assertIn("name: sandfab-tools", compose)
        self.assertIn("-v sandfab-tools:/home/sandfab/.local", script)
        self.assertNotIn("volume rm -f sandfab-tools", script,
                         "reset must keep the tools volume")


if __name__ == "__main__":
    unittest.main()
