#!/usr/bin/env python3
"""Install optional Sandfab clients and skills, then offer interactive logins."""

import argparse
import getpass
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()
PREFIX = HOME / ".local"
CAVEMAN = "https://raw.githubusercontent.com/JuliusBrussee/caveman/v5.1.0/install.sh"
GITLAB_HOST = "gitlab.apps.ge-healthcare.net"


@dataclass(frozen=True)
class Client:
    label: str
    login: tuple[str, ...]
    npm: str | None = None
    deb: str | None = None
    skills: str | None = None


CLIENTS = {
    "codex": Client(
        "OpenAI Codex", ("login", "--device-auth"), npm="@openai/codex", skills="codex"
    ),
    "copilot": Client(
        "GitHub Copilot",
        ("login", "--device-code"),
        npm="@github/copilot",
        skills="copilot",
    ),
    "claude": Client(
        "Claude Code",
        ("auth", "login"),
        npm="@anthropic-ai/claude-code@2.1.337",
        skills="claude",
    ),
    "kiro-cli": Client("Kiro", ("login",), skills="kiro"),
    "glab": Client(
        "GitLab CLI",
        (
            "auth",
            "login",
            "--hostname",
            GITLAB_HOST,
            "--git-protocol",
            "https",
            "--stdin",
        ),
        deb="https://gitlab.com/gitlab-org/cli/-/releases/v1.58.0/downloads/glab_1.58.0_linux_amd64.deb",
    ),
    "gh": Client(
        "GitHub CLI",
        ("auth", "login"),
        deb="https://github.com/cli/cli/releases/download/v2.80.0/gh_2.80.0_linux_amd64.deb",
    ),
}


def ask(prompt: str) -> bool:
    return input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def download(url: str, dest: Path):
    run(
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--location",
        "--retry",
        "2",
        "--proto",
        "=https",
        "--output",
        dest,
        url,
    )


def install(name: str):
    client = CLIENTS[name]
    if shutil.which(name):
        print(f"{client.label} is already installed.")
        return
    print(f"Installing {client.label}...", flush=True)
    (PREFIX / "bin").mkdir(parents=True, exist_ok=True)
    if client.npm:
        run(
            "npm",
            "install",
            "--global",
            "--prefix",
            PREFIX,
            "--no-fund",
            "--no-audit",
            client.npm,
        )
    elif client.deb:
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "client.deb"
            download(client.deb, package)
            run("dpkg-deb", "--extract", package, tmp)
            shutil.copy2(Path(tmp) / "usr/bin" / name, PREFIX / "bin" / name)
        if name == "glab":
            run("glab", "config", "set", "git_protocol", "https", "-g")
    elif name == "kiro-cli":
        with tempfile.TemporaryDirectory() as tmp:
            installer = Path(tmp) / "kiro.sh"
            download("https://cli.kiro.dev/install", installer)
            run("bash", installer, "--no-modify-path")
    run(name, "--version")


def install_skills(providers: list[str]):
    with tempfile.TemporaryDirectory() as tmp:
        installer = Path(tmp) / "caveman.sh"
        download(CAVEMAN, installer)
        flags = [arg for provider in providers for arg in ("--only", provider)]
        run("bash", installer, "--non-interactive", *flags, cwd=tmp)


def login(name: str):
    command = (name, *CLIENTS[name].login)
    if name == "glab":
        token = getpass.getpass(
            f"GitLab token for {GITLAB_HOST} (Enter to skip): "
        ).strip()
        if token:
            run(*command, input=token + "\n", text=True)
    else:
        run(*command)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--install",
        nargs="+",
        choices=CLIENTS,
        help="Install selected tools without login prompts",
    )
    parser.add_argument(
        "--caveman",
        action="store_true",
        help="Include Caveman skills for the selected AI clients",
    )
    args = parser.parse_args(argv)
    if args.caveman and not any(CLIENTS[n].skills for n in args.install or []):
        parser.error("--caveman requires --install with at least one AI client")

    os.environ["PATH"] = f"{PREFIX / 'bin'}:{os.environ['PATH']}"
    os.environ.setdefault("NPM_CONFIG_CACHE", str(HOME / ".cache/npm"))
    print("Sandfab tool setup")
    interactive = args.install is None
    failures = []

    def attempt(label, action, *values, **kwargs):
        try:
            action(*values, **kwargs)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"{label} failed. {exc}")
            failures.append(label)
            return False
        return True

    ready = []
    for name, client in CLIENTS.items():
        if interactive:
            if not shutil.which(name) and not ask(f"Install {client.label} ({name})?"):
                continue
        elif name not in args.install:
            continue
        if attempt(client.label, install, name):
            ready.append(name)

    providers = [CLIENTS[n].skills for n in ready if CLIENTS[n].skills]
    if providers and (interactive or args.caveman):
        print(
            "Optional Caveman bundle includes skills and hooks. "
            "During testing, the installer reported a critical Snyk alert for "
            "caveman-stats. Review the bundle before enabling it.",
            flush=True,
        )
        if args.caveman or ask(f"Install Caveman for {', '.join(providers)}?"):
            attempt("Caveman", install_skills, providers)

    if interactive:
        checkout = (
            Path(os.environ.get("SANDFAB_WORK_ROOT", HOME / "work"))
            / "pcs-ai-engineering"
        )
        script = checkout / "scripts/assemble-copilot.sh"
        if (
            "copilot" in ready
            and script.is_file()
            and ask(
                "Install PCS Premium Monitoring Copilot skills and agents from the local checkout?"
            )
        ):
            attempt(
                "PCS skills",
                run,
                "bash",
                script,
                "--product-line",
                "premium-monitoring",
                cwd=checkout,
            )
        for name in ready:
            label = CLIENTS[name].label
            if ask(f"Log in to {label}?"):
                attempt(f"{label} login", login, name)
    if failures:
        print("Setup incomplete. Failed steps:", ", ".join(failures))
        return 1
    print("Setup complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
