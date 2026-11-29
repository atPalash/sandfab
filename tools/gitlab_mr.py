#!/usr/bin/env python3
"""Create a GitLab MR from the recent local commits (made by you or an AI agent).

Takes the commits on HEAD that are not yet on origin/TARGET, pushes them to a
source branch and opens (or reuses) a merge request.

- On a feature branch: that branch is pushed and used as the MR source.
- On the target branch (e.g. main): a new branch mr/<slug>-<stamp> is pushed
  from HEAD; your local checkout is left unchanged.

Usage: gitlab_mr.py [-C REPO] [-b TARGET] [-s SOURCE] [-t TITLE] [-d DESC] [--draft]
       gitlab_mr.py --list [-b TARGET] [-s SOURCE]    # list open MRs
Token: GITLAB_TOKEN or ~/.gitlab-token.
"""

import argparse
import os
import re
import subprocess
import time
from pathlib import Path

import gitlab

URL = os.environ.get("GITLAB_URL", "https://gitlab.apps.ge-healthcare.net")
PROJECT = os.environ.get("GITLAB_PROJECT", "223050330/sandfab")
TOKEN_FILE = Path.home() / ".gitlab-token"


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()


def recent_commits(repo: str, target: str) -> list[dict]:
    git(repo, "fetch", "--quiet", "origin", target)
    sep, end = "\x1f", "\x1e"
    out = git(repo, "log", "--reverse", f"--format=%h{sep}%an{sep}%s{sep}%b{end}", f"origin/{target}..HEAD")
    commits = []
    for rec in filter(None, (r.strip() for r in out.split(end))):
        sha, author, subject, body = rec.split(sep, 3)
        commits.append({"sha": sha, "author": author, "subject": subject, "body": body.strip()})
    return commits


def describe(commits: list[dict]) -> str:
    lines = ["## Commits", ""]
    for c in commits:
        lines.append(f"- `{c['sha']}` {c['subject']} ({c['author']})")
        lines += [f"  > {l}" if l else "  >" for l in c["body"].splitlines()]
    return "\n".join(lines) + "\n"


def get_project():
    token = os.environ.get("GITLAB_TOKEN") or TOKEN_FILE.read_text().strip()
    return gitlab.Gitlab(URL, private_token=token).projects.get(PROJECT)


def list_open_mrs(target: str | None = None, source: str | None = None, project=None) -> list:
    """Return the open merge requests of the project, newest first.

    Optionally filter by target and/or source branch.
    """
    project = project or get_project()
    filters = {"state": "opened", "order_by": "created_at", "sort": "desc", "get_all": True}
    if target:
        filters["target_branch"] = target
    if source:
        filters["source_branch"] = source
    return project.mergerequests.list(**filters)


def create_mr(repo: str = ".", target: str | None = None, source: str | None = None,
              title: str | None = None, description: str | None = None, draft: bool = False):
    project = get_project()
    target = target or project.default_branch

    commits = recent_commits(repo, target)
    if not commits:
        raise SystemExit(f"No commits on HEAD ahead of origin/{target}; nothing to merge.")

    if not title:
        title = commits[0]["subject"] if len(commits) == 1 else commits[-1]["subject"]
    current = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not source:
        if current not in ("HEAD", target):
            source = current
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "change"
            source = f"mr/{slug}-{int(time.time())}"
    if source == target:
        raise SystemExit("Source and target branch must differ.")

    git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{source}")

    existing = project.mergerequests.list(source_branch=source, target_branch=target, state="opened")
    if existing:
        return existing[0], commits

    if draft and not title.lower().startswith("draft:"):
        title = f"Draft: {title}"
    body = (description.strip() + "\n\n" if description else "") + describe(commits)
    mr = project.mergerequests.create({
        "source_branch": source,
        "target_branch": target,
        "title": title[:255],
        "description": body,
        "remove_source_branch": True,
    })
    return mr, commits


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-C", "--repo", default=".", help="git repo path (default: cwd)")
    p.add_argument("-b", "--target", help="target branch (default: project default branch)")
    p.add_argument("-s", "--source", help="source branch name (default: current or auto-generated)")
    p.add_argument("-t", "--title", help="MR title (default: latest commit subject)")
    p.add_argument("-d", "--description", help="extra text placed above the commit list")
    p.add_argument("--draft", action="store_true", help="mark the MR as draft")
    p.add_argument("--list", action="store_true", help="list open MRs (optionally filtered by -b/-s) and exit")
    a = p.parse_args()
    if a.list:
        for mr in list_open_mrs(a.target, a.source):
            print(f"!{mr.iid} {mr.title} ({mr.source_branch} -> {mr.target_branch})\n    {mr.web_url}")
        raise SystemExit(0)
    mr, commits = create_mr(a.repo, a.target, a.source, a.title, a.description, a.draft)
    print(f"!{mr.iid} {mr.title} ({len(commits)} commit{'s' * (len(commits) != 1)})\n    {mr.web_url}")
