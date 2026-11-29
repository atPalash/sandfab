#!/usr/bin/env python3
"""List open GitLab issues with a given label. Token: GITLAB_TOKEN or ~/.gitlab-token."""

import os
import sys
from pathlib import Path

import gitlab

URL = os.environ.get("GITLAB_URL", "https://gitlab.apps.ge-healthcare.net")
PROJECT = os.environ.get("GITLAB_PROJECT", "223050330/sandfab")
TOKEN_FILE = Path.home() / ".gitlab-token"


def get_issues(label: str = "sandfab", state: str = "opened") -> list:
    token = os.environ.get("GITLAB_TOKEN") or TOKEN_FILE.read_text().strip()
    gl = gitlab.Gitlab(URL, private_token=token)
    return gl.projects.get(PROJECT).issues.list(labels=[label], state=state, get_all=True)


if __name__ == "__main__":
    for issue in get_issues(*sys.argv[1:2]):
        print(f"#{issue.iid} {issue.title}\n    {issue.description}")
