#!/usr/bin/env python3

import argparse
import json
import subprocess
import sys
from pathlib import Path


def run(*args, cwd):
    return subprocess.check_output(
        args, cwd=cwd, text=True
    ).strip()


def fetch(repo, issue_file, label):
    issues = json.loads(run(
        "gh", "issue", "list",
        "--label", label,
        "--state", "open",
        "--search", "-linked:pr sort:created-asc",
        "--limit", "1",
        "--json", "number,title,body",
        cwd=repo,
    ))

    if not issues:
        sys.exit(f"No open issues found with label '{label}' without a linked PR")

    issue = issues[0]
    branch = f"fix/issue-{issue['number']}"

    run("git", "switch", "-c", branch, cwd=repo)

    issue_file.write_text(json.dumps(issue, indent=2), encoding="utf-8")

    print(f"#{issue['number']} {issue['title']}\n\n{issue['body']}")


def pr(repo, issue_file, base):
    if not issue_file.exists():
        sys.exit("No saved issue. Run fetch first.")

    issue = json.loads(issue_file.read_text(encoding="utf-8"))
    branch = f"fix/issue-{issue['number']}"

    if run("git", "branch", "--show-current", cwd=repo) != branch:
        sys.exit(f"Expected branch '{branch}'")

    run("git", "push", "-u", "origin", branch, cwd=repo)

    url = run(
        "gh", "pr", "create",
        "--head", branch,
        "--base", base,
        "--title", issue["title"],
        "--body", f"{issue['body']}\n\nCloses #{issue['number']}",
        cwd=repo,
    )

    print(url)
    issue_file.unlink()


def main():
    parser = argparse.ArgumentParser(
        description="Fetch GitHub issues and create linked pull requests."
    )
    parser.add_argument("command", choices=["fetch", "pr"])
    parser.add_argument("base", nargs="?", help="base branch for the pull request (required for pr)")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--label", default="bug")

    args = parser.parse_args()
    repo = args.repo.expanduser().resolve()

    if not repo.is_dir():
        sys.exit(f"Directory does not exist: {repo}")

    git_dir = Path(run("git", "rev-parse", "--absolute-git-dir", cwd=repo))
    issue_file = git_dir / "issue.json"

    if args.command == "fetch":
        if args.base is not None:
            parser.error("fetch does not take a base branch")
        fetch(repo, issue_file, args.label)
    else:
        if args.base is None:
            parser.error("pr requires the branch to merge into")
        pr(repo, issue_file, args.base)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except OSError as error:
        sys.exit(str(error))
