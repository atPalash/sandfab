#!/usr/bin/env python3
"""First-use wizard for Sandfab's persistent AI and forge tools."""

import getpass
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


HOME = Path(os.environ.get("HOME", str(Path.home())))

CLAUDE_CODE_VERSION = "2.1.337"
CAVEMAN_VERSION = "v5.1.0"
GLAB_VERSION = "1.58.0"
GH_VERSION = "2.80.0"
MATTPOCOCK_MARKETPLACE = "mattpocock/skills"
MATTPOCOCK_PLUGIN = "mattpocock-skills@mattpocock"


@dataclass(frozen=True)
class CommandSpec:
    label: str
    command: tuple[str, ...]
    arguments: tuple[str, ...] = ()
    prompt_arguments: tuple[tuple[str, str], ...] = ()


def ask(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}


def run_command(spec: CommandSpec) -> bool:
    command = [*spec.command, *spec.arguments]
    executable = shutil.which(command[0])
    if executable is None:
        print(f"Skipping {spec.label}: {command[0]} is not installed.")
        return False
    for argument, prompt in spec.prompt_arguments:
        value = getpass.getpass(f"\n{prompt} (Enter to skip): ").strip()
        if not value:
            return False
        command.extend((argument, value))
    print(f"\nStarting {spec.label}. Complete its prompts, then return here.")
    result = subprocess.run(command)
    if result.returncode:
        print(f"{spec.label} exited with status {result.returncode}.")
        return False
    return True


@dataclass(frozen=True)
class Tool:
    label: str
    binary: str
    login: CommandSpec
    install: tuple[tuple[str, ...], ...]
    post_install: tuple[tuple[str, ...], ...] = ()
    git_helpers: tuple[tuple[str, str], ...] = ()


def local_dir() -> Path:
    return HOME / ".local"


def is_installed(binary: str) -> bool:
    return (local_dir() / "bin" / binary).is_file()


def configure_git_helper(key: str, helper: str) -> bool:
    existing = subprocess.run(
        ["git", "config", "--global", "--get-all", key],
        capture_output=True, text=True)
    if helper in (existing.stdout or "").splitlines():
        return True
    result = subprocess.run(
        ["git", "config", "--global", "--add", key, helper])
    return result.returncode == 0


def run_commands(commands: tuple[tuple[str, ...], ...]) -> bool:
    for command in commands:
        result = subprocess.run(list(command))
        if result.returncode:
            print(f"Command failed ({result.returncode}): {' '.join(command)}")
            return False
    return True


def tarball_install(binary: str, version: str, url: str,
                    extra: tuple[str, ...] = ()) -> tuple[tuple[str, ...], ...]:
    archive = local_dir() / f"{binary}_{version}_linux_amd64.tar.gz"
    return (
        ("curl", "-fsSL", "-o", str(archive), url),
        ("tar", "-xzf", str(archive), *extra, "-C", str(local_dir())),
        ("rm", "-f", str(archive)),
    )


def build_tools() -> list[Tool]:
    local = str(local_dir())
    return [
        Tool(
            "GitHub Copilot", "copilot",
            CommandSpec("GitHub Copilot", ("copilot", "login", "--device-code")),
            (("npm", "install", "-g", "--prefix", local, "@github/copilot"),),
        ),
        Tool(
            "Kiro", "kiro-cli",
            CommandSpec("Kiro", ("kiro-cli", "login")),
            (("sh", "-c", "curl -fsSL https://cli.kiro.dev/install | bash"),),
        ),
        Tool(
            "Claude Code", "claude",
            CommandSpec("Claude Code", ("claude",)),
            (("npm", "install", "-g", "--prefix", local,
              f"@anthropic-ai/claude-code@{CLAUDE_CODE_VERSION}"),),
        ),
        Tool(
            "GitLab", "glab",
            CommandSpec(
                "GitLab",
                ("glab", "auth", "login", "--hostname",
                 "gitlab.apps.ge-healthcare.net", "--git-protocol", "https"),
                prompt_arguments=(("--token", "GitLab token"),),
            ),
            tarball_install(
                "glab", GLAB_VERSION,
                f"https://gitlab.com/gitlab-org/cli/-/releases/"
                f"v{GLAB_VERSION}/downloads/"
                f"glab_{GLAB_VERSION}_linux_amd64.tar.gz"),
            (
                ("glab", "config", "set", "git_protocol", "https", "-g"),
            ),
            (("credential.helper", "!glab auth git-credential"),),
        ),
        Tool(
            "GitHub CLI", "gh",
            CommandSpec("GitHub CLI", ("gh", "auth", "login")),
            tarball_install(
                "gh", GH_VERSION,
                f"https://github.com/cli/cli/releases/download/"
                f"v{GH_VERSION}/gh_{GH_VERSION}_linux_amd64.tar.gz",
                ("--strip-components=1",)),
            (),
            (("credential.https://github.com.helper",
              "!gh auth git-credential"),),
        ),
    ]


def install_caveman(missing: list[str]) -> bool:
    script = local_dir() / ".caveman-install.sh"
    only = tuple(arg for client in missing for arg in ("--only", client))
    return run_commands((
        ("curl", "-fsSL",
         f"https://raw.githubusercontent.com/JuliusBrussee/caveman/"
         f"{CAVEMAN_VERSION}/install.sh", "-o", str(script)),
        ("bash", str(script), *only, "--non-interactive"),
        ("rm", "-f", str(script)),
    ))


def install_mattpocock() -> bool:
    # Registering an already-registered marketplace exits non-zero; the
    # plugin install below is the step that must succeed.
    subprocess.run(
        ["copilot", "plugin", "marketplace", "add", MATTPOCOCK_MARKETPLACE])
    result = subprocess.run(
        ["copilot", "plugin", "install", MATTPOCOCK_PLUGIN])
    return result.returncode == 0


def main() -> int:
    print("Sandfab first-use setup")
    print("======================")
    print("This wizard installs the tools you select into ~/.local, then logs them in.")
    print("Installed tools and client configuration live in persistent volumes.")

    for directory in (HOME / ".copilot", HOME / ".claude",
                      HOME / ".kiro", HOME / ".config",
                      local_dir() / "bin"):
        directory.mkdir(parents=True, exist_ok=True)
    # kiro "startUrl": "https://gehc-master.awsapps.com/start/#/", "region": "us-east-1"

    failures: list[str] = []
    installed: set[str] = set()
    for tool in build_tools():
        if is_installed(tool.binary):
            print(f"{tool.label} already installed; skipping install.")
            installed.add(tool.binary)
        elif not ask(f"Install {tool.label}?"):
            print(f"Skipping {tool.label}: not installed. "
                  "Rerun fuw.py to install it later.")
            continue
        else:
            print(f"\nInstalling {tool.label}...")
            if not run_commands(tool.install):
                print(f"Skipping login for {tool.label}: install failed.")
                failures.append(tool.label)
                continue
            installed.add(tool.binary)

        for key, helper in tool.git_helpers:
            if not configure_git_helper(key, helper):
                print(f"Could not configure git credential helper for {tool.label}.")
                failures.append(tool.label)
        if tool.post_install and not run_commands(tool.post_install):
            print(f"Post-install configuration failed for {tool.label}.")
            failures.append(tool.label)
        if ask(f"Log in to {tool.label}?"):
            run_command(tool.login)

    # The pinned installer lands each client in a different place (verified
    # live): Claude as a plugin, Copilot skills under ~/.agents, Kiro skills.
    caveman_clients = [
        ("copilot", "copilot", (
            HOME / ".copilot" / "caveman",
            HOME / ".agents" / "skills" / "caveman" / "SKILL.md",
        )),
        ("claude", "claude", (
            HOME / ".claude" / "skills" / "caveman" / "SKILL.md",
            HOME / ".claude" / "plugins" / "cache" / "caveman" / "caveman"
            / CAVEMAN_VERSION.removeprefix("v") / "skills" / "caveman"
            / "SKILL.md",
            HOME / ".claude" / "plugins" / "marketplaces" / "caveman"
            / "skills" / "caveman" / "SKILL.md",
        )),
        ("kiro", "kiro-cli",
         (HOME / ".kiro" / "skills" / "caveman" / "SKILL.md",)),
    ]
    present = [(key, markers) for key, binary, markers in caveman_clients
               if binary in installed]
    missing = [key for key, markers in present
               if not any(marker.exists() for marker in markers)]
    if not present:
        print("\nSkipping Caveman: no supported AI client is installed. "
              "Install GitHub Copilot, Claude Code, or Kiro first, "
              "then rerun fuw.py.")
    elif not missing:
        print("\nCaveman already installed for every installed client; skipping.")
    elif ask(f"Install Caveman skills for {', '.join(missing)}?"):
        print("\nInstalling Caveman skills...")
        if not install_caveman(missing):
            failures.append("Caveman")

    mattpocock_marker = (HOME / ".copilot" / "installed-plugins"
                         / "mattpocock" / "mattpocock-skills")
    if "copilot" not in installed:
        print("\nSkipping Matt Pocock skills: GitHub Copilot is not installed. "
              "Install GitHub Copilot first, then rerun fuw.py.")
    elif mattpocock_marker.exists():
        print("\nMatt Pocock skills already installed; skipping.")
    elif ask("Install Matt Pocock skills for GitHub Copilot?"):
        print("\nInstalling Matt Pocock skills...")
        if not install_mattpocock():
            failures.append("Matt Pocock skills")

    if failures:
        print(f"\nSetup finished with failures: "
              f"{', '.join(dict.fromkeys(failures))}. "
              "Rerun fuw.py to retry the failed tools.")
        return 1
    print("\nSetup complete. You can now close this terminal.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
