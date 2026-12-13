#!/usr/bin/env python3
"""First-use wizard for Sandfab's persistent AI and forge tools."""

import getpass
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


HOME = Path(os.environ.get("HOME", str(Path.home())))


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


def main() -> int:
    print("Sandfab first-use setup")
    print("======================")
    print("This wizard stores client configuration in Sandfab's persistent volumes.")

    for directory in (HOME / ".copilot", HOME / ".claude",
                      HOME / ".kiro", HOME / ".config"):
        directory.mkdir(parents=True, exist_ok=True)
    # kiro "startUrl": "https://gehc-master.awsapps.com/start/#/", "region": "us-east-1"
    logins = [
        CommandSpec("GitHub Copilot", ("copilot", "login", "--device-code")),
        CommandSpec("Kiro", ("kiro-cli", "login")),
        CommandSpec("Claude Code", ("claude",)),
        CommandSpec(
            "GitLab",
            (
                "glab",
                "auth",
                "login",
                "--hostname",
                "gitlab.apps.ge-healthcare.net",
                "--git-protocol",
                "https",
            ),
            prompt_arguments=(("--token", "GitLab token"),),
        ),
        CommandSpec("GitHub CLI", ("gh", "auth", "login")),
    ]
    for spec in logins:
        if ask(f"Log in to {spec.label}?"):
            run_command(spec)

    print("\nSetup complete. You can now close this terminal.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
