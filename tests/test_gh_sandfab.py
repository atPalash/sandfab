"""Tests for tools/gh_sandfab.py (pure helpers + dry-run CLI paths)."""

import importlib.util
import unittest
from datetime import datetime
from pathlib import Path

_TOOL = Path(__file__).resolve().parent.parent / "tools" / "gh_sandfab.py"
_spec = importlib.util.spec_from_file_location("gh_sandfab", _TOOL)
gh_sandfab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gh_sandfab)


class GhSandfabTest(unittest.TestCase):
    def test_slugify_matches_old_bash(self):
        self.assertEqual(
            gh_sandfab.slugify("Scrollable Stages (top \u2192 bottom)"),
            "scrollable-stages-top-bottom",
        )
        self.assertEqual(gh_sandfab.slugify("  Fix: login--crash!! "), "fix-login-crash")
        long = gh_sandfab.slugify("word " * 20)
        self.assertLessEqual(len(long), 40)
        self.assertFalse(long.endswith("-"))

    def test_branch_name_format(self):
        when = datetime(2026, 12, 11, 20, 25)
        self.assertEqual(
            gh_sandfab.branch_name("Fix login crash", when),
            "sandfab/fix-login-crash-112025",
        )

    def test_map_issues_maps_fields(self):
        raw = [
            {"number": 1, "title": "A", "body": "body-a"},
            {"number": 3, "title": "C", "body": None},
        ]
        self.assertEqual(
            gh_sandfab.map_issues(raw),
            [
                {"number": 1, "title": "A", "description": "body-a"},
                {"number": 3, "title": "C", "description": ""},
            ],
        )

    def test_open_pr_issue_numbers_from_body_and_refs(self):
        prs = [
            {"number": 13, "body": "## Resolved issues\n\n- Closes #10 \u2014 T",
             "closingIssuesReferences": []},
            {"number": 14, "body": "Fixes #3 and resolves #4",
             "closingIssuesReferences": [{"number": 5}]},
        ]
        self.assertEqual(
            gh_sandfab.open_pr_issue_numbers(prs), {10, 3, 4, 5})

    def test_exclude_covered_drops_issues_in_open_prs(self):
        issues = [
            {"number": 10, "title": "A", "description": ""},
            {"number": 11, "title": "B", "description": ""},
        ]
        self.assertEqual(
            gh_sandfab.exclude_covered(issues, {10}),
            [{"number": 11, "title": "B", "description": ""}],
        )

    def test_extract_issues_from_noisy_log(self):
        noisy = (
            '[{"number": 10, "title": "T", "description": "D"}]\n'
            "remote: Enumerating objects: 5, done.\n"
            "Switched to a new branch 'sandfab/x-112025'\n"
        )
        self.assertEqual(
            gh_sandfab.extract_issues(noisy),
            [{"number": 10, "title": "T", "description": "D"}],
        )

    def test_extract_issues_from_input_file_header(self):
        text = "## Input: fetch/issue\n\n[{\"number\": 1, \"title\": \"T\"}]\n"
        self.assertEqual(gh_sandfab.extract_issues(text)[0]["number"], 1)

    def test_extract_issues_rejects_missing_array(self):
        with self.assertRaises(ValueError):
            gh_sandfab.extract_issues("no json here")

    def test_render_pr_title_and_body(self):
        title, body = gh_sandfab.render_pr([
            {"number": 10, "title": "Scrollable Stages"},
            {"number": 11, "title": "Fix login"},
        ])
        self.assertEqual(title, "Scrollable Stages")
        self.assertEqual(
            body,
            "## Resolved issues\n\n"
            "- Closes #10 \u2014 Scrollable Stages\n"
            "- Closes #11 \u2014 Fix login",
        )

    def test_run_failure_surfaces_stderr_and_exit_code(self):
        import io, sys
        from contextlib import redirect_stderr
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            gh_sandfab.run([sys.executable, "-c",
                            "import sys; print('boom', file=sys.stderr); sys.exit(3)"])
        self.assertEqual(ctx.exception.code, 3)
        self.assertIn("boom", err.getvalue())

    def test_pr_no_commits_ahead_returns_1(self):
        import shutil, subprocess, tempfile, os
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(["git", *a], cwd=tmp, check=True,
                               capture_output=True, text=True)
            git("init", "-q", "-b", "main")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "T")
            Path(tmp, "f.txt").write_text("x", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "init")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            issues = os.path.join(tmp, "issues.json")
            Path(issues).write_text(
                '[{"number": 1, "title": "T", "description": "d"}]',
                encoding="utf-8")
            self.assertEqual(
                gh_sandfab.main(["pr", "--issues-file", issues,
                                 "--base", "main", "--repo-dir", tmp]), 1)

    def test_cleanup_message_strips_fences_and_label(self):
        raw = "```\nCommit message: feat(x): add thing\n\nWhy body here.\n```\n"
        self.assertEqual(
            gh_sandfab.cleanup_message(raw),
            ("feat(x): add thing", "Why body here."))

    def test_cleanup_message_skips_ai_preamble(self):
        raw = ("Writing commit message per caveman-commit skill.\n\n"
               "\u25cf skill(caveman-commit)\n\n"
               "fix(app): fix greeting output\n")
        self.assertEqual(
            gh_sandfab.cleanup_message(raw),
            ("fix(app): fix greeting output", ""))

    def test_cleanup_message_caps_subject(self):
        subject, _ = gh_sandfab.cleanup_message("fix: " + "word " * 30)
        self.assertLessEqual(len(subject), 72)
        self.assertFalse(subject.endswith(" "))

    def test_fallback_message_from_issue_title(self):
        subject, body = gh_sandfab.fallback_message(
            [{"number": 1, "title": "Scrollable Stages"}])
        self.assertEqual(subject, "fix: scrollable Stages")
        self.assertEqual(body, "")

    def test_commit_no_changes_is_noop_and_message_dry_run(self):
        import shutil, subprocess, tempfile, os, io
        from contextlib import redirect_stdout
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(["git", *a], cwd=tmp, check=True,
                               capture_output=True, text=True)
            git("init", "-q", "-b", "main")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "T")
            Path(tmp, "f.txt").write_text("x", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "init")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gh_sandfab.main(
                    ["commit", "--repo-dir", tmp, "--message", "feat: x"])
            self.assertEqual(rc, 0)
            self.assertIn("No changes to commit.", out.getvalue())
            Path(tmp, "f.txt").write_text("y", encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = gh_sandfab.main(
                    ["commit", "--repo-dir", tmp,
                     "--message", "feat: change f", "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn("feat: change f", out.getvalue())
            head = subprocess.run(
                ["git", "log", "--oneline", "-1"], cwd=tmp,
                capture_output=True, text=True).stdout
            self.assertIn("init", head)

    def test_tool_exclude_pathspec_inside_repo(self):
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(
            gh_sandfab.tool_exclude_pathspec(str(repo_root)),
            ":(exclude)tools/")

    def test_tool_exclude_pathspec_outside_repo(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(gh_sandfab.tool_exclude_pathspec(tmp))

    def test_issues_dry_run_prints_gh_command(self):
        self.assertEqual(gh_sandfab.main(["issues", "--dry-run"]), 0)

    def test_pr_dry_run_renders_without_gh(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "issue.md")
            Path(path).write_text(
                'noise\n[{"number": 7, "title": "Seven", "description": "d"}]\n'
                "git noise\n",
                encoding="utf-8",
            )
            self.assertEqual(
                gh_sandfab.main(["pr", "--issues-file", path, "--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main()
