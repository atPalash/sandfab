"""Stage handoff (intents/handoff.md): automatic inputs, brief, and result.md.

Contract exercised here:
- context.job_inputs(run, job) -> list[JobState] in input order.
- context.prepare_job(run, job) -> dict[str, str] job env; deletes stale
  result.md / inputs/ / AGENTS.md / input.md, then writes redacted
  inputs/<stage>/<job>.md, AGENTS.md, and the combined input file.
- context.finalize_result(job) fills result.md (agent-written wins, else the
  cleaned terminal log), sets job.warnings, raises context.ResultError.
- context.read_result(path, secret_names) -> redacted result text.
- runner: finalization always runs; ResultError marks the job FAILED.
"""

import asyncio
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandfab import config, context, registry, runner
from sandfab.models import JobDef, PipelineDef
from sandfab.runner import build_run, execute_run, mark_prior_stages_complete, start_stage
from sandfab.states import JobStatus, PipelineStatus


def _run(stages, jobs, secrets=()):
    """jobs: (name, stage) or (name, stage, inputs)."""
    defs = []
    for spec in jobs:
        name, stage = spec[0], spec[1]
        kwargs = {"inputs": spec[2]} if len(spec) > 2 else {}
        defs.append(JobDef(name=name, stage=stage, script=["true"], **kwargs))
    return build_run(
        PipelineDef(name="p", stages=stages, jobs=defs, secrets=list(secrets))
    )


def _job(run, key):
    stage, name = key.split("/")
    return next(
        j for s in run.stages if s.name == stage for j in s.jobs if j.name == name
    )


def _write_result(job, text):
    job.work_dir.mkdir(parents=True, exist_ok=True)
    (job.work_dir / "result.md").write_text(text, encoding="utf-8")


def _write_log(job, data: bytes):
    job.log_path.parent.mkdir(parents=True, exist_ok=True)
    job.log_path.write_bytes(data)


class _TmpWorkRoot:
    def setUp(self):
        self._prev_env = os.environ.get("SANDFAB_WORK_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["SANDFAB_WORK_ROOT"] = self._tmp.name
        importlib.reload(config)
        registry.runs.clear()

    def tearDown(self):
        registry.runs.clear()
        if self._prev_env is None:
            os.environ.pop("SANDFAB_WORK_ROOT", None)
        else:
            os.environ["SANDFAB_WORK_ROOT"] = self._prev_env
        importlib.reload(config)
        self._tmp.cleanup()


# -- inputs and brief ------------------------------------------------------


class JobInputsTest(_TmpWorkRoot, unittest.TestCase):
    def _keys(self, run, key):
        return [f"{j.stage}/{j.name}" for j in context.job_inputs(run, _job(run, key))]

    def test_default_is_previous_stage_in_definition_order(self):
        run = _run(["a", "b", "c"], [("x", "a"), ("y", "a"), ("z", "b"), ("w", "c")])
        self.assertEqual(self._keys(run, "a/x"), [])
        self.assertEqual(self._keys(run, "b/z"), ["a/x", "a/y"])
        self.assertEqual(self._keys(run, "c/w"), ["b/z"])

    def test_explicit_inputs_replace_default_in_order(self):
        run = _run(
            ["a", "b", "c"],
            [("x", "a"), ("y", "a"), ("z", "b"), ("w", "c", ["a/y", "b/z", "a/x"])],
        )
        self.assertEqual(self._keys(run, "c/w"), ["a/y", "b/z", "a/x"])

    def test_empty_inputs_means_none(self):
        run = _run(["a", "b"], [("x", "a"), ("z", "b", [])])
        self.assertEqual(self._keys(run, "b/z"), [])


class PrepareJobTest(_TmpWorkRoot, unittest.TestCase):
    def test_writes_redacted_inputs_brief_combined_file_and_env(self):
        run = _run(["a", "b"], [("x", "a"), ("y", "a"), ("z", "b")], secrets=["MY_SECRET"])
        x, y, z = _job(run, "a/x"), _job(run, "a/y"), _job(run, "b/z")
        _write_result(x, "x says token=abc123 hunter22\n")
        _write_result(y, "y result\n")

        with patch.dict(os.environ, {"MY_SECRET": "hunter22"}):
            env = context.prepare_job(run, z)

        x_input = z.work_dir / "inputs" / "a" / "x.md"
        self.assertNotIn("hunter22", x_input.read_text())
        self.assertNotIn("abc123", x_input.read_text())
        self.assertIn("x says", x_input.read_text())
        # Upstream result.md is never modified.
        self.assertIn("hunter22", (x.work_dir / "result.md").read_text())

        self.assertEqual(env["RESULT"], str(z.work_dir / "result.md"))
        self.assertEqual(env["INPUTS_DIR"], str(z.work_dir / "inputs"))
        self.assertEqual(env["SANDFAB_JOB_DIR"], str(z.work_dir))

        combined = Path(env["INPUT_FILE"]).read_text()
        self.assertLess(combined.index("## Input: a/x"), combined.index("## Input: a/y"))
        self.assertIn("y result", combined)
        self.assertNotIn("hunter22", combined)

        brief = (z.work_dir / "AGENTS.md").read_text()
        self.assertIn("b/z", brief)
        self.assertIn("a/x", brief)
        self.assertIn(str(x_input), brief)
        self.assertIn(str(z.work_dir / "result.md"), brief)

    def test_no_input_job_gets_empty_inputs_and_brief(self):
        run = _run(["a"], [("x", "a")])
        x = _job(run, "a/x")

        env = context.prepare_job(run, x)

        self.assertTrue((x.work_dir / "inputs").is_dir())
        self.assertEqual(list((x.work_dir / "inputs").iterdir()), [])
        self.assertEqual(Path(env["INPUT_FILE"]).read_text(), "")
        self.assertIn("no inputs", (x.work_dir / "AGENTS.md").read_text().lower())

    def test_missing_upstream_result_is_noted(self):
        run = _run(["a", "b"], [("x", "a"), ("z", "b")])
        z = _job(run, "b/z")

        context.prepare_job(run, z)

        self.assertEqual((z.work_dir / "inputs" / "a" / "x.md").read_text(), "")
        self.assertIn("not available", (z.work_dir / "AGENTS.md").read_text())

    def test_stale_files_removed_but_user_files_kept(self):
        run = _run(["a"], [("x", "a")])
        x = _job(run, "a/x")
        _write_result(x, "stale result")
        (x.work_dir / "inputs" / "old").mkdir(parents=True)
        (x.work_dir / "inputs" / "old" / "j.md").write_text("stale input")
        (x.work_dir / "AGENTS.md").write_text("stale brief")
        (x.work_dir / "keep.txt").write_text("user file")

        context.prepare_job(run, x)

        self.assertFalse((x.work_dir / "result.md").exists())
        self.assertFalse((x.work_dir / "inputs" / "old").exists())
        self.assertNotIn("stale brief", (x.work_dir / "AGENTS.md").read_text())
        self.assertEqual((x.work_dir / "keep.txt").read_text(), "user file")


# -- result finalization ---------------------------------------------------


class FinalizeResultTest(_TmpWorkRoot, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.run_state = _run(["a"], [("x", "a")])
        self.job = _job(self.run_state, "a/x")
        context.prepare_job(self.run_state, self.job)
        self.result = self.job.work_dir / "result.md"

    def test_agent_written_result_kept(self):
        _write_log(self.job, b"terminal noise\r\n")
        self.result.write_text("the answer\n")

        context.finalize_result(self.job)

        self.assertEqual(self.result.read_text(), "the answer\n")
        self.assertEqual(self.job.warnings, [])

    def test_falls_back_to_cleaned_log(self):
        _write_log(self.job, b"\x1b[1;32mhello\x1b[0m\r\nspin\rworld\r\n")

        context.finalize_result(self.job)

        self.assertEqual(self.result.read_text().strip(), "hello\nworld")
        self.assertEqual(self.job.warnings, [])

    def test_typed_line_removes_only_one_echo(self):
        _write_log(self.job, b"yes\r\nyes\r\n")
        (self.job.log_path.parent / "input.log").write_bytes(b"yes\r")

        context.finalize_result(self.job)

        self.assertEqual(self.result.read_text().strip(), "yes")

    def test_full_screen_without_result_warns(self):
        _write_log(self.job, b"\x1b[?1049hTUI frame\x1b[?1049lbye\r\n")

        context.finalize_result(self.job)

        self.assertTrue(self.result.is_file())
        self.assertTrue(any("no result.md" in w for w in self.job.warnings))

    def test_full_screen_with_result_does_not_warn(self):
        _write_log(self.job, b"\x1b[?1049hTUI frame\x1b[?1049l")
        self.result.write_text("answer")

        context.finalize_result(self.job)

        self.assertEqual(self.job.warnings, [])

    def test_empty_result_warns(self):
        _write_log(self.job, b"")

        context.finalize_result(self.job)

        self.assertEqual(self.result.read_text(), "")
        self.assertTrue(any("empty result" in w for w in self.job.warnings))

    def test_result_path_is_directory_raises(self):
        _write_log(self.job, b"output\r\n")
        self.result.mkdir()

        with self.assertRaises(context.ResultError):
            context.finalize_result(self.job)


class ReadResultTest(_TmpWorkRoot, unittest.TestCase):
    def test_redacts_declared_secrets_and_patterns(self):
        path = Path(self._tmp.name) / "result.md"
        path.write_text("value hunter22 and password=letmein\n")

        with patch.dict(os.environ, {"MY_SECRET": "hunter22"}):
            text = context.read_result(path, ["MY_SECRET"])

        self.assertNotIn("hunter22", text)
        self.assertNotIn("letmein", text)
        self.assertIn("***", text)


# -- runner wiring ---------------------------------------------------------


class ScriptedPty:
    """Fake PtySession whose wait() runs a per-job action (writing files as the
    job would) and returns a per-job exit code. `block` jobs wait until kill()."""

    instances: dict[str, "ScriptedPty"] = {}

    def __init__(self, script, data_dir, control_dir, extra_env=None, *,
                 actions=None, codes=None, block=()):
        self.script = script
        self.data_dir = Path(data_dir)
        self.control_dir = Path(control_dir)
        self.extra_env = extra_env or {}
        self._action = (actions or {}).get(self.data_dir.name)
        self._code = (codes or {}).get(self.data_dir.name, 0)
        self._block = self.data_dir.name in block
        self._killed = asyncio.Event()
        ScriptedPty.instances[self.data_dir.name] = self

    async def start(self):
        self.control_dir.mkdir(parents=True, exist_ok=True)
        (self.control_dir / "console.log").write_bytes(b"")
        return self

    async def wait(self):
        if self._action:
            self._action(self)
        if self._block:
            await self._killed.wait()
            return -9
        return self._code

    def log(self, data: bytes):
        with open(self.control_dir / "console.log", "ab") as fh:
            fh.write(data)

    def kill(self):
        self._killed.set()

    def stop(self):
        pass

    def cont(self):
        pass

    def close(self):
        pass

    def is_waiting_on_input(self):
        return False


def _scripted(**kwargs):
    ScriptedPty.instances = {}

    def factory(script, data_dir, control_dir, extra_env=None):
        return ScriptedPty(script, data_dir, control_dir, extra_env, **kwargs)

    return factory


class RunnerHandoffTest(_TmpWorkRoot, unittest.IsolatedAsyncioTestCase):
    async def test_job_env_has_handoff_vars_and_no_legacy_vars(self):
        run = _run(["a", "b"], [("x", "a"), ("z", "b")])
        z = _job(run, "b/z")

        with patch.object(runner, "PtySession", _scripted()):
            await start_stage(run, run.stages[1])

        env = z.pty.extra_env
        self.assertEqual(env["RESULT"], str(z.work_dir / "result.md"))
        self.assertEqual(env["SANDFAB_JOB_DIR"], str(z.work_dir))
        self.assertTrue(Path(env["INPUT_FILE"]).is_file())
        for legacy in ("PREV", "CONTEXT", "CONTEXT_RAW", "CONTEXT_DIR"):
            self.assertNotIn(legacy, env)

    async def test_result_flows_to_next_stage(self):
        seen = {}

        def produce(pty):
            pty.log(b"from x\r\n")

        def consume(pty):
            seen["input"] = (pty.data_dir / "inputs" / "a" / "x.md").read_text()

        run = _run(["a", "b"], [("x", "a"), ("z", "b")])
        with patch.object(
            runner, "PtySession", _scripted(actions={"x": produce, "z": consume})
        ):
            await execute_run(run)

        self.assertEqual(run.status, PipelineStatus.SUCCESS)
        self.assertEqual(seen["input"].strip(), "from x")

    async def test_failed_job_still_gets_result(self):
        run = _run(["a"], [("x", "a")])
        x = _job(run, "a/x")
        with patch.object(
            runner, "PtySession",
            _scripted(actions={"x": lambda p: p.log(b"boom\r\n")}, codes={"x": 1}),
        ):
            await execute_run(run)

        self.assertEqual(x.status, JobStatus.FAILED)
        self.assertEqual((x.work_dir / "result.md").read_text().strip(), "boom")

    async def test_result_error_marks_job_failed(self):
        run = _run(["a"], [("x", "a")])
        x = _job(run, "a/x")

        def make_dir(pty):
            (pty.data_dir / "result.md").mkdir()

        with patch.object(runner, "PtySession", _scripted(actions={"x": make_dir})):
            await execute_run(run)

        self.assertEqual(x.status, JobStatus.FAILED)
        self.assertIn("result", x.error)
        self.assertEqual(run.status, PipelineStatus.FAILED)

    async def test_cancel_still_finalizes_result(self):
        run = _run(["a"], [("x", "a")])
        x = _job(run, "a/x")
        registry.runs["p"] = run

        with patch.object(
            runner, "PtySession",
            _scripted(actions={"x": lambda p: p.log(b"partial\r\n")}, block={"x"}),
        ):
            runner.start_run(run)
            for _ in range(100):
                if x.pty is not None:
                    break
                await asyncio.sleep(0.01)
            runner.cancel("p")
            for _ in range(100):
                if (x.work_dir / "result.md").is_file():
                    break
                await asyncio.sleep(0.01)

        self.assertEqual(run.status, PipelineStatus.CANCELLED)
        self.assertEqual((x.work_dir / "result.md").read_text().strip(), "partial")

    async def test_from_stage_marks_earlier_jobs_reused(self):
        run = _run(["a", "b"], [("x", "a"), ("z", "b")])

        mark_prior_stages_complete(run, 1)

        self.assertEqual(_job(run, "a/x").status, JobStatus.SUCCESS)
        self.assertTrue(_job(run, "a/x").reused)
        self.assertFalse(_job(run, "b/z").reused)


if __name__ == "__main__":
    unittest.main()
