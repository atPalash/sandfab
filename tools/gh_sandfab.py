#!/usr/bin/env python3
"""GitHub helpers for Sandfab pipelines (replaces inline gh/jq bash).

Usage:
  gh_sandfab.py issues [--label sandfab] [--output FILE] [--dry-run]
      Print open issues as JSON [{number, title, description}],
      excluding issues already covered by an open PR (via its
      closingIssuesReferences or a Closes/Fixes/Resolves #N line).
      Exits 130 with "Cancelled: No issues found." on stderr when
      none remain (matches the old fetch/issue job contract).

  gh_sandfab.py branch --issues-file issues.json [--base github/dev]
                       [--repo-dir DIR] [--dry-run]
      Reset to origin/<base> and create branch sandfab/{slug}-{DDHHMM},
      slug from the first issue title. Prints "Created branch: ...".

  gh_sandfab.py pr --issues-file "$INPUTS_DIR/fetch/issue.md"
                   [--base github/dev] [--dry-run]
      Create a PR for the issues in the file (first JSON array in the
      text wins, so noisy terminal-log results are fine), then mark
      each issue status="In review" via the API.

  gh_sandfab.py commit [--issues-file FILE] [--message MSG] [--dry-run]
      Stage all changes and commit with an AI-generated Conventional
      Commits message (copilot -p over the staged diff; falls back to
      the first issue title). No-op when nothing is staged.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

EXIT_NO_ISSUES = 130


def run(cmd, cwd=None):
    proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if proc.returncode != 0:
        if proc.stderr.strip():
            print(proc.stderr.rstrip(), file=sys.stderr)
        raise SystemExit(proc.returncode)
    return proc


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:40].rstrip("-")


def branch_name(title: str, when: datetime) -> str:
    return f"sandfab/{slugify(title)}-{when.strftime('%d%H%M')}"


def map_issues(raw_issues):
    """Map gh --json output to {number, title, description}."""
    return [
        {
            "number": issue["number"],
            "title": issue["title"],
            "description": issue.get("body") or "",
        }
        for issue in raw_issues
    ]


_CLOSES_RE = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)", re.IGNORECASE)


def open_pr_issue_numbers(prs):
    """Issue numbers covered by open PRs, from closingIssuesReferences
    and Closes/Fixes/Resolves #N lines in PR bodies (the latter covers
    PRs whose base is not the default branch, which GitHub does not
    auto-link)."""
    numbers = set()
    for pr in prs:
        for ref in pr.get("closingIssuesReferences") or []:
            if isinstance(ref, dict) and "number" in ref:
                numbers.add(ref["number"])
        for match in _CLOSES_RE.finditer(pr.get("body") or ""):
            numbers.add(int(match.group(1)))
    return numbers


def exclude_covered(issues, covered):
    return [i for i in issues if i["number"] not in covered]


def extract_issues(text: str):
    """Return the first top-level JSON array in text (noise tolerant)."""
    start = text.find("[")
    if start < 0:
        raise ValueError("no JSON array found in input")
    value, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(value, list):
        raise ValueError("first JSON value is not an array")
    return value


def render_pr(issues):
    if not issues:
        raise ValueError("no issues to put in PR")
    title = issues[0]["title"]
    lines = "\n".join(
        f"- Closes #{i['number']} \u2014 {i['title']}" for i in issues)
    return title, f"## Resolved issues\n\n{lines}"


def cmd_issues(args) -> int:
    cmd = ["gh", "issue", "list",
           "--label", args.label,
           "--state", args.state,
           "--limit", str(args.limit),
           "--json", "number,title,body"]
    pr_cmd = ["gh", "pr", "list",
              "--state", "open",
              "--limit", "1000",
              "--json", "number,title,body,closingIssuesReferences"]
    if args.dry_run:
        print(" ".join(cmd))
        print(" ".join(pr_cmd))
        return 0
    raw = json.loads(run(cmd, cwd=args.repo_dir).stdout)
    prs = json.loads(run(pr_cmd, cwd=args.repo_dir).stdout)
    issues = exclude_covered(map_issues(raw), open_pr_issue_numbers(prs))
    if not issues:
        print("Cancelled: No issues found.", file=sys.stderr)
        return EXIT_NO_ISSUES
    text = json.dumps(issues, indent=2, ensure_ascii=False)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    return 0


def load_issues(path):
    with open(path, encoding="utf-8") as fh:
        return extract_issues(fh.read())


def cmd_branch(args) -> int:
    issues = load_issues(args.issues_file)
    if not issues:
        print("Cancelled: No issues found.", file=sys.stderr)
        return EXIT_NO_ISSUES
    name = branch_name(issues[0]["title"], datetime.now())
    commands = [
        ["git", "fetch", "origin", args.base],
        ["git", "checkout", args.base],
        ["git", "reset", "--hard", f"origin/{args.base}"],
        ["git", "checkout", "-b", name],
    ]
    if args.dry_run:
        for cmd in commands:
            print(" ".join(cmd))
        print(f"Created branch: {name}")
        return 0
    for cmd in commands:
        run(cmd, cwd=args.repo_dir)
    print(f"Created branch: {name}")
    return 0


def cmd_pr(args) -> int:
    issues = load_issues(args.issues_file)
    title, body = render_pr(issues)
    create_cmd = ["gh", "pr", "create", "--base", args.base,
                  "--title", title, "--body", body]
    label_cmds = [
        ["gh", "api", "--method", "PATCH",
         f"repos/{{owner}}/{{repo}}/issues/{i['number']}",
         "-f", "status=In review"]
        for i in issues
    ]
    if args.dry_run:
        print(f"title: {title}")
        print(f"body:\n{body}")
        for cmd in [create_cmd, *label_cmds]:
            print(" ".join(cmd))
        return 0
    ahead = run(["git", "rev-list", "--count", f"origin/{args.base}..HEAD"],
                cwd=args.repo_dir).stdout.strip()
    if ahead == "0":
        print(f"error: no commits between {args.base} and HEAD "
              "\u2014 nothing to PR (implement stage made no changes?)",
              file=sys.stderr)
        return 1
    print(run(create_cmd, cwd=args.repo_dir).stdout.strip())
    for cmd, issue in zip(label_cmds, issues):
        run(cmd, cwd=args.repo_dir)
        print(f"Issue #{issue['number']} marked as In review")
    return 0


def cleanup_message(text: str):
    """Extract (subject, body) from raw AI output: drop code fences and
    label prefixes, cap the subject at 72 chars."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            continue
        lines.append(line.rstrip())
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and lines[0].lower().startswith("commit message:"):
        lines[0] = lines[0].split(":", 1)[1].strip()
    # AI output may carry preamble chatter ("Writing commit message...",
    # skill lines); start at the first Conventional-Commits subject.
    cc_re = re.compile(
        r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)"
        r"(\([^)]*\))?!?:\s+\S")
    for idx, line in enumerate(lines):
        if cc_re.match(line.strip()):
            lines = lines[idx:]
            break
    if not lines or not lines[0].strip():
        return "", ""
    subject = lines[0].strip().strip('"').strip("'")
    if len(subject) > 72:
        subject = subject[:72].rsplit(" ", 1)[0].rstrip()
    body = "\n".join(lines[1:]).strip()
    return subject, body


def fallback_message(issues):
    title = issues[0]["title"].strip() if issues else "apply pipeline changes"
    subject = f"fix: {title[:1].lower() + title[1:] if title else title}"
    if len(subject) > 72:
        subject = subject[:72].rsplit(" ", 1)[0].rstrip()
    return subject, ""


def ai_commit_message(diff_stat: str, diff: str, issues) -> str:
    titles = "; ".join(i["title"] for i in issues)
    prompt = (
        "Write a Git commit message for the staged diff below, following "
        "Conventional Commits: subject '<type>(<scope>): <imperative summary>' "
        "with subject <=50 chars, no trailing period. Add a body only if the "
        "'why' is not obvious from the subject. Output ONLY the commit "
        "message, no code fences, no explanation.\n\n"
        + (f"Issues being resolved: {titles}\n\n" if titles else "")
        + f"Diff stat:\n{diff_stat}\n\nDiff (truncated):\n{diff[:12000]}"
    )
    proc = subprocess.run(
        ["copilot", "--allow-all-tools", "--allow-all-paths", "-p", prompt],
        text=True, capture_output=True)
    if proc.returncode != 0:
        return ""
    subject, body = cleanup_message(proc.stdout)
    return "\n\n".join(part for part in (subject, body) if part)


def tool_exclude_pathspec(repo_dir):
    """Pathspec excluding this script's own directory from `git add`,
    so an untracked tools/ copy is never swept into a pipeline commit.
    None when the script lives outside the repo."""
    root = Path(repo_dir or ".").resolve()
    try:
        rel = Path(__file__).resolve().parent.relative_to(root)
    except ValueError:
        return None
    if str(rel) == ".":
        return None
    return f":(exclude){rel.as_posix()}/"


def cmd_commit(args) -> int:
    issues = []
    if args.issues_file:
        try:
            issues = load_issues(args.issues_file)
        except (OSError, ValueError):
            issues = []
    add_cmd = ["git", "add", "-A"]
    exclude = tool_exclude_pathspec(args.repo_dir)
    if exclude:
        add_cmd += ["--", ".", exclude]
    run(add_cmd, cwd=args.repo_dir)
    diff_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=args.repo_dir)
    if diff_check.returncode == 0:
        print("No changes to commit.")
        return 0
    diff_stat = run(["git", "diff", "--cached", "--stat"],
                    cwd=args.repo_dir).stdout
    diff = run(["git", "diff", "--cached"], cwd=args.repo_dir).stdout
    message = args.message or ""
    if not message and not args.dry_run:
        message = ai_commit_message(diff_stat, diff, issues)
    if not message:
        subject, body = fallback_message(issues)
        message = "\n\n".join(part for part in (subject, body) if part)
    if args.dry_run:
        print(f"would commit with message:\n{message}")
        print("--- staged files ---")
        print(run(["git", "diff", "--cached", "--name-only"],
                  cwd=args.repo_dir).stdout)
        return 0
    cmd = ["git", "commit", "-m", message]
    out = run(cmd, cwd=args.repo_dir).stdout.strip()
    print(out)
    print(f"Committed: {message.splitlines()[0]}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_issues = sub.add_parser("issues", help="list issues as JSON")
    p_issues.add_argument("--label", default="sandfab")
    p_issues.add_argument("--state", default="open")
    p_issues.add_argument("--limit", type=int, default=1000)
    p_issues.add_argument("--repo-dir", default=None)
    p_issues.add_argument("--output", default=None,
                          help="write JSON to FILE instead of stdout")
    p_issues.add_argument("--dry-run", action="store_true",
                          help="print the gh command without running it")
    p_issues.set_defaults(func=cmd_issues)

    p_branch = sub.add_parser("branch", help="create a timestamped issue branch")
    p_branch.add_argument("--issues-file", required=True)
    p_branch.add_argument("--base", default="github/dev")
    p_branch.add_argument("--repo-dir", default=None)
    p_branch.add_argument("--dry-run", action="store_true",
                          help="print git commands without running them")
    p_branch.set_defaults(func=cmd_branch)

    p_pr = sub.add_parser("pr", help="create PR and mark issues In review")
    p_pr.add_argument("--issues-file", default=None,
                      help="default: $INPUTS_DIR/fetch/issue.md")
    p_pr.add_argument("--base", default="github/dev")
    p_pr.add_argument("--repo-dir", default=None)
    p_pr.add_argument("--dry-run", action="store_true",
                      help="print title/body/commands without running gh")
    p_pr.set_defaults(func=cmd_pr)

    p_commit = sub.add_parser("commit", help="stage all and commit (AI message)")
    p_commit.add_argument("--issues-file", default=None,
                          help="issues JSON for AI context/fallback title; "
                               "default: $INPUTS_DIR/fetch/issue.md if set")
    p_commit.add_argument("--message", default=None,
                          help="commit message instead of AI generation")
    p_commit.add_argument("--repo-dir", default=None)
    p_commit.add_argument("--dry-run", action="store_true",
                          help="show message/staged files without committing")
    p_commit.set_defaults(func=cmd_commit)

    args = parser.parse_args(argv)
    if getattr(args, "issues_file", None) is None and args.command == "pr":
        inputs_dir = os.environ.get("INPUTS_DIR")
        if not inputs_dir:
            parser.error("pr requires --issues-file or $INPUTS_DIR")
        args.issues_file = os.path.join(inputs_dir, "fetch", "issue.md")
    elif getattr(args, "issues_file", None) is None and args.command == "commit":
        inputs_dir = os.environ.get("INPUTS_DIR")
        if inputs_dir:
            args.issues_file = os.path.join(inputs_dir, "fetch", "issue.md")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
