import os
import json
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import yaml

from sandfab import cli
from sandfab.states import PipelineStatus


class CliIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.definitions = self.root / "definitions"
        self.definitions.mkdir()
        self.env = os.environ.copy()
        self.env["SANDFAB_WORK_ROOT"] = str(self.root)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_pipeline(self, name="demo", jobs=None, stages=None):
        data = {
            "name": name,
            "stages": stages or ["build"],
            "jobs": jobs or [
                {"name": "hello", "stage": "build", "script": ["echo hello"]},
            ],
        }
        path = self.definitions / f"{name}.yml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def _run(self, *args, input=None):
        return subprocess.run(
            [sys.executable, "-m", "sandfab.cli", *args],
            cwd=Path(__file__).parents[1],
            env=self.env,
            input=input,
            text=True,
            capture_output=True,
            timeout=20,
        )

    def test_list_and_run_named_pipeline(self):
        self._write_pipeline()

        listed = self._run("list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("demo\t", listed.stdout)
        self.assertNotIn("/examples/", listed.stdout)

        result = self._run("demo", "run", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        # A very short job may transition from PENDING to SUCCESS before the
        # polling watcher gets its first tick.
        self.assertIn("[build/hello] PENDING", result.stdout)
        self.assertIn("[build/hello] SUCCESS", result.stdout)
        self.assertIn("demo: SUCCESS", result.stdout)
        self.assertEqual(
            (self.root / "pipeline/demo/build/hello").is_dir(),
            True,
        )
        status = self._run("demo", "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(
            status.stdout.splitlines(),
            ["demo\tSUCCESS", "  build\tSUCCESS", "    hello\tSUCCESS"],
        )

    def test_failed_stage_skips_downstream_stage_and_returns_failure(self):
        self._write_pipeline(
            jobs=[
                {"name": "build", "stage": "build", "script": ["echo bad", "exit 3"]},
                {"name": "test", "stage": "test", "script": ["echo should-not-run"]},
            ],
            stages=["build", "test"],
        )

        result = self._run("demo", "run", "--yes")
        self.assertEqual(result.returncode, 1)
        self.assertIn("[build/build] FAILED", result.stdout)
        self.assertIn("[test/test] SKIPPED", result.stdout)
        self.assertIn("demo: FAILED", result.stdout)
        self.assertNotIn("should-not-run", result.stdout)

        status = self._run("demo", "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn(
            "log: "
            f"{self.root}/.sandfab/demo/build/build/console.log",
            status.stdout,
        )
        self.assertIn("bad", status.stdout)

    def test_invalid_target_returns_user_facing_error(self):
        result = self._run("missing", "run")

        self.assertEqual(result.returncode, 2)
        self.assertIn("error: no pipeline 'missing'", result.stderr)

    def test_command_first_pipeline_syntax_is_rejected(self):
        result = self._run("run", "demo")

        self.assertEqual(result.returncode, 2)
        self.assertIn("pipeline name comes first", result.stderr)

    def test_completed_pipeline_can_be_run_again_without_prefix_session_match(self):
        self._write_pipeline()
        first = self._run("demo", "run", "--yes")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self._run("demo", "run", "--yes")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("demo: SUCCESS", second.stdout)

    def test_duplicate_copies_definition_with_new_name(self):
        source = self._write_pipeline(
            jobs=[{
                "name": "hello",
                "stage": "build",
                "script": ["echo copied"],
            }]
        )

        result = self._run("demo", "duplicate", "clone")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("duplicated demo -> clone", result.stdout)
        clone = self.definitions / "clone.yml"
        self.assertTrue(clone.exists())
        self.assertEqual(
            self._run("clone", "run", "--yes").returncode,
            0,
        )
        self.assertEqual(
            yaml.safe_load(clone.read_text(encoding="utf-8"))["name"],
            "clone",
        )
        self.assertEqual(source.read_text(encoding="utf-8").count("demo"), 1)

    def test_duplicate_rejects_existing_or_invalid_name(self):
        self._write_pipeline()

        existing = self._run("demo", "duplicate", "demo")
        self.assertEqual(existing.returncode, 2)
        self.assertIn("already exists", existing.stderr)

        invalid = self._run("demo", "duplicate", "../escape")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("invalid pipeline name", invalid.stderr)

    def test_rerun_prompt_can_cancel_or_confirm_cleanup(self):
        self._write_pipeline(
            jobs=[{
                "name": "write",
                "stage": "build",
                "script": ["echo fresh > result.txt"],
            }]
        )
        first = self._run("demo", "run", "--yes")
        self.assertEqual(first.returncode, 0, first.stderr)

        cancelled = self._run("demo", "run", input="n\n")
        self.assertEqual(cancelled.returncode, 1)
        self.assertIn("aborted.", cancelled.stdout)
        self.assertEqual(
            (self.root / "pipeline/demo/build/write/result.txt").read_text(),
            "fresh\n",
        )

        backed_up = self._run("demo", "run", input="b\n")
        self.assertEqual(backed_up.returncode, 0, backed_up.stderr)
        self.assertIn("backup created:", backed_up.stdout)
        backups = list(
            (self.root / "backups/demo").glob("*/pipeline/build/write/result.txt")
        )
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "fresh\n")

        confirmed = self._run("demo", "run", input="y\n")
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        self.assertIn("demo: SUCCESS", confirmed.stdout)

    def test_from_stage_reuses_prior_output(self):
        self._write_pipeline(
            jobs=[
                {
                    "name": "produce",
                    "stage": "build",
                    "script": ["echo retained > artifact.txt"],
                },
                {
                    "name": "consume",
                    "stage": "test",
                    "script": [
                        "cat "
                        + str(self.root / "pipeline/demo/build/produce/artifact.txt")
                    ],
                },
            ],
            stages=["build", "test"],
        )
        first = self._run("demo", "run", "--yes")
        self.assertEqual(first.returncode, 0, first.stderr)

        partial = self._run("demo", "run", "--from-stage", "test", "--yes")
        self.assertEqual(partial.returncode, 0, partial.stderr)
        self.assertIn("[test/consume] SUCCESS", partial.stdout)
        self.assertEqual(
            (self.root / "pipeline/demo/build/produce/artifact.txt").read_text(),
            "retained\n",
        )

    def test_from_stage_refused_when_earlier_job_failed(self):
        self._write_pipeline(
            jobs=[
                {"name": "compile", "stage": "build", "script": ["echo ok"]},
                {"name": "unit", "stage": "test", "script": ["exit 1"]},
                {"name": "ship", "stage": "deploy", "script": ["echo shipped"]},
            ],
            stages=["build", "test", "deploy"],
        )
        first = self._run("demo", "run", "--yes")
        self.assertNotEqual(first.returncode, 0)
        self.assertTrue((self.root / "pipeline/demo/test").is_dir())

        refused = self._run("demo", "run", "--from-stage", "deploy", "--yes")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("test", refused.stderr)
        self.assertFalse((self.root / "pipeline/demo/deploy/ship/result.md").exists())

    def test_status_marks_missing_tmux_run_as_orphaned(self):
        runs_root = self.root / ".sandfab" / "runs"
        runs_root.mkdir(parents=True)
        (runs_root / "demo.json").write_text(
            '{"name":"demo","status":"RUNNING","session":"sandfab-demo"}\n',
            encoding="utf-8",
        )
        with (
            mock.patch.object(cli.config, "RUNS_ROOT", runs_root),
            mock.patch.object(cli.shutil, "which", return_value="/usr/bin/tmux"),
            mock.patch.object(cli, "_session_exists", return_value=False),
        ):
            self.assertEqual(cli.cmd_status("demo"), 0)

        self.assertEqual(
            yaml.safe_load(
                (runs_root / "demo.json").read_text(encoding="utf-8")
            )["status"],
            PipelineStatus.ORPHANED.value,
        )

    def test_cancel_preserves_stage_and_job_status_snapshot(self):
        runs_root = self.root / ".sandfab" / "runs"
        runs_root.mkdir(parents=True)
        snapshot = {
            "name": "demo",
            "status": "RUNNING",
            "session": "sandfab-demo",
            "stages": [{
                "name": "build",
                "status": "RUNNING",
                "jobs": [{"name": "hello", "status": "RUNNING"}],
            }],
        }
        (runs_root / "demo.json").write_text(
            json.dumps(snapshot) + "\n", encoding="utf-8"
        )
        with (
            mock.patch.object(cli.config, "RUNS_ROOT", runs_root),
            mock.patch.object(cli.shutil, "which", return_value="/usr/bin/tmux"),
            mock.patch.object(cli, "_session_exists", return_value=True),
            mock.patch.object(
                cli.subprocess, "run",
                return_value=mock.Mock(returncode=0, stderr=""),
            ),
        ):
            self.assertEqual(cli.cmd_cancel("demo"), 0)

        data = yaml.safe_load(
            (runs_root / "demo.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["status"], PipelineStatus.CANCELLED.value)
        self.assertEqual(data["stages"], snapshot["stages"])


if __name__ == "__main__":
    unittest.main()
