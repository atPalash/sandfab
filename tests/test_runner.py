import asyncio
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandfab import config, registry, runner
from sandfab.context import StageContext
from sandfab.models import JobDef, PipelineDef
from sandfab.runner import (
    JobState,
    RunState,
    StageState,
    await_stage,
    build_run,
    execute_run,
    mark_prior_stages_complete,
    poll_wait_states,
    resume,
    start_run,
    start_stage,
)
from sandfab.states import JobStatus, PipelineStatus


# -- fakes -----------------------------------------------------------------


class FakePty:
    """A PtySession stand-in for the unit tests: wait() returns a code chosen
    by the job's data-dir name, and the signal/teardown calls are recorded."""

    def __init__(
        self, script, data_dir, control_dir, codes, prev_output="", extra_env=None
    ):
        self.extra_env = extra_env or {}
        self.script = script
        self.data_dir = Path(data_dir)
        self.control_dir = Path(control_dir)
        self._codes = codes
        self.prev_output = prev_output
        self.started = False
        self.stopped = False
        self.conted = False
        self.closed = False
        self.waiting = False

    async def start(self):
        self.started = True
        return self

    async def wait(self):
        return self._codes.get(self.data_dir.name, 0)

    def stop(self):
        self.stopped = True

    def cont(self):
        self.conted = True

    def close(self):
        self.closed = True

    def is_waiting_on_input(self):
        return self.waiting


def _fake_pty_factory(codes):
    def factory(script, data_dir, control_dir, prev_output="", extra_env=None):
        return FakePty(script, data_dir, control_dir, codes, prev_output, extra_env)

    return factory


def _definition(name, stages, jobs):
    return PipelineDef(
        name=name,
        stages=stages,
        jobs=[JobDef(name=n, stage=s, script=script) for n, s, script in jobs],
    )


# -- unit tests ------------------------------------------------------------


class ExecuteRunUnitTest(unittest.IsolatedAsyncioTestCase):
    async def test_skip_propagation_sets_started_events(self):
        definition = _definition(
            "skipprop",
            ["build", "test"],
            [("compile", "build", ["exit 1"]), ("unit", "test", ["true"])],
        )
        run = build_run(definition)
        with patch.object(runner, "PtySession", _fake_pty_factory({"compile": 1})):
            await execute_run(run)

        compile_job = run.stages[0].jobs[0]
        unit_job = run.stages[1].jobs[0]
        self.assertEqual(compile_job.status, JobStatus.FAILED)
        self.assertEqual(unit_job.status, JobStatus.SKIPPED)
        # The skip branch releases any PENDING WebSocket waiter (FINDING 1).
        self.assertTrue(unit_job.started.is_set())
        self.assertEqual(run.status, PipelineStatus.FAILED)

    async def test_normal_completion_sets_success(self):
        definition = _definition(
            "allgood",
            ["build"],
            [("a", "build", ["true"]), ("b", "build", ["true"])],
        )
        run = build_run(definition)
        with patch.object(runner, "PtySession", _fake_pty_factory({})):
            await execute_run(run)

        self.assertEqual(run.status, PipelineStatus.SUCCESS)
        self.assertTrue(all(j.status == JobStatus.SUCCESS for j in run.stages[0].jobs))

    async def test_from_stage_skips_earlier_and_runs_later(self):
        # --from-stage: earlier stage marked reused (SUCCESS, never spawned),
        # start_index drives execution from the later stage only.
        definition = _definition(
            "fromstage",
            ["ask", "report"],
            [("q", "ask", ["true"]), ("r", "report", ["true"])],
        )
        run = build_run(definition)
        mark_prior_stages_complete(run, 1)
        ask = run.stages[0].jobs[0]
        report = run.stages[1].jobs[0]

        # Earlier stage is already SUCCESS with its waiter released, no PTY.
        self.assertEqual(ask.status, JobStatus.SUCCESS)
        self.assertTrue(ask.started.is_set())
        self.assertIsNone(ask.pty)

        with patch.object(
            runner.context, "build_stage_context", lambda *_: StageContext()
        ), patch.object(runner, "PtySession", _fake_pty_factory({})):
            await execute_run(run, start_index=1)

        # The skipped stage was never spawned; the later stage ran and the run
        # succeeds.
        self.assertIsNone(ask.pty)
        self.assertIsNone(ask.started_at)  # blank elapsed in the dashboard
        self.assertIsNotNone(report.pty)
        self.assertEqual(report.status, JobStatus.SUCCESS)
        self.assertEqual(run.status, PipelineStatus.SUCCESS)

    async def test_terminal_status_not_overwriting_timedout(self):
        definition = _definition("to", ["build"], [("a", "build", ["true"])])
        run = build_run(definition)
        run.status = PipelineStatus.TIMEDOUT  # as if the timer already fired
        with patch.object(runner, "PtySession", _fake_pty_factory({})):
            await execute_run(run)

        # The guard keeps the TIMEDOUT status (FINDING 2).
        self.assertEqual(run.status, PipelineStatus.TIMEDOUT)

    async def test_execute_run_cancels_timer_on_completion(self):
        definition = _definition("timercancel", ["build"], [("a", "build", ["true"])])
        run = build_run(definition)
        run.timer = asyncio.ensure_future(asyncio.sleep(100))
        with patch.object(runner, "PtySession", _fake_pty_factory({})):
            await execute_run(run)

        with self.assertRaises(asyncio.CancelledError):
            await run.timer


class StageUnitTest(unittest.IsolatedAsyncioTestCase):
    async def test_await_stage_skips_terminal_jobs(self):
        definition = _definition(
            "term",
            ["build"],
            [("done", "build", ["true"]), ("live", "build", ["true"])],
        )
        run = build_run(definition)
        done, live = run.stages[0].jobs
        done.status = JobStatus.SUCCESS  # terminal, pty stays None
        live.status = JobStatus.RUNNING
        live.pty = FakePty(live.script, live.work_dir, live.log_path.parent, {})

        # await_stage must await only the live job's PTY and never touch the
        # terminal one (whose None PTY would raise if awaited).
        await await_stage(run.stages[0])

        self.assertIsNone(done.pty)
        self.assertEqual(done.status, JobStatus.SUCCESS)
        self.assertEqual(live.status, JobStatus.SUCCESS)

    async def test_resume_in_flight_start_stage_idempotent(self):
        definition = _definition(
            "resumeflight",
            ["build"],
            [("revived", "build", ["true"]), ("fresh", "build", ["true"])],
        )
        run = build_run(definition)
        revived, fresh = run.stages[0].jobs

        # revived already holds a live PTY (a job the timeout caught mid-run);
        # fresh never started (pty is None, still PENDING).
        revived_pty = FakePty(revived.script, revived.work_dir, revived.log_path.parent, {})
        revived_pty.started = True
        revived.pty = revived_pty
        revived.status = JobStatus.RUNNING

        with patch.object(runner, "PtySession", _fake_pty_factory({})):
            await start_stage(run, run.stages[0])
            # start_stage must not respawn revived and must spawn fresh.
            self.assertIs(revived.pty, revived_pty)
            self.assertIsNotNone(fresh.pty)
            self.assertTrue(fresh.pty.started)
            self.assertEqual(fresh.status, JobStatus.RUNNING)
            # await_stage never awaits wait() on a None PTY.
            await await_stage(run.stages[0])

        self.assertEqual(revived.status, JobStatus.SUCCESS)
        self.assertEqual(fresh.status, JobStatus.SUCCESS)


class WaitDetectionUnitTest(unittest.TestCase):
    def test_poll_toggles_only_running_or_wait(self):
        run = RunState(
            pipeline_name="poll",
            stages=[
                StageState(
                    name="s",
                    jobs=[
                        JobState("blocking", "s", [], Path("/w"), Path("/l"),
                                 status=JobStatus.RUNNING,
                                 pty=FakePty([], "/d", "/c", {})),
                        JobState("unblocked", "s", [], Path("/w"), Path("/l"),
                                 status=JobStatus.WAIT,
                                 pty=FakePty([], "/d", "/c", {})),
                        JobState("pending", "s", [], Path("/w"), Path("/l"),
                                 status=JobStatus.PENDING),
                        JobState("frozen", "s", [], Path("/w"), Path("/l"),
                                 status=JobStatus.TIMEDOUT,
                                 pty=FakePty([], "/d", "/c", {})),
                    ],
                )
            ],
        )
        blocking, unblocked, pending, frozen = run.stages[0].jobs
        blocking.pty.waiting = True   # now detected waiting -> WAIT
        unblocked.pty.waiting = False  # no longer waiting -> RUNNING
        frozen.pty.waiting = True      # must be ignored (not RUNNING/WAIT)

        poll_wait_states(run)

        self.assertEqual(blocking.status, JobStatus.WAIT)
        self.assertEqual(unblocked.status, JobStatus.RUNNING)
        self.assertEqual(pending.status, JobStatus.PENDING)
        self.assertEqual(frozen.status, JobStatus.TIMEDOUT)


# -- integration tests (real bash) -----------------------------------------


async def _wait_until(cond, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


class RunnerIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        registry.definitions.clear()
        registry.runs.clear()
        self._runs: list[RunState] = []
        # Pin WORK_ROOT to our own writable tmpdir so the real bash jobs write
        # under a directory that exists regardless of what prior test modules
        # left in config's module globals.
        self._prev_env = os.environ.get("SANDFAB_WORK_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["SANDFAB_WORK_ROOT"] = self._tmp.name
        importlib.reload(config)

    def tearDown(self):
        for run in self._runs:
            for stage in run.stages:
                for job in stage.jobs:
                    if job.pty is not None:
                        try:
                            job.pty.kill()
                        except Exception:
                            pass
                        job.pty.close()
        registry.definitions.clear()
        registry.runs.clear()
        if self._prev_env is None:
            os.environ.pop("SANDFAB_WORK_ROOT", None)
        else:
            os.environ["SANDFAB_WORK_ROOT"] = self._prev_env
        importlib.reload(config)
        self._tmp.cleanup()

    async def test_cross_stage_file_sharing(self):
        name = "share"
        producer_dir = config.PIPELINE_ROOT / name / "build" / "producer"
        definition = _definition(
            name,
            ["build", "test"],
            [
                ("producer", "build", ["echo shared-data > out.txt"]),
                ("consumer", "test", [f"cat {producer_dir}/out.txt"]),
            ],
        )
        run = build_run(definition)
        self._runs.append(run)
        await asyncio.wait_for(execute_run(run), timeout=20)

        producer = run.stages[0].jobs[0]
        consumer = run.stages[1].jobs[0]
        self.assertEqual(run.status, PipelineStatus.SUCCESS)
        self.assertEqual(producer.status, JobStatus.SUCCESS)
        self.assertEqual(consumer.status, JobStatus.SUCCESS)
        self.assertEqual(consumer.exit_code, 0)
        await _wait_until(lambda: consumer.log_path.exists())
        self.assertIn(b"shared-data", consumer.log_path.read_bytes())

    async def test_prev_stage_output_injected_as_env(self):
        name = "chain"
        definition = _definition(
            name,
            ["prepare", "ask"],
            [("q", "prepare", ["true"]), ("c", "ask", ["true"])],
        )
        run = build_run(definition)
        self._runs.append(run)
        # Simulate the prepare job having produced output.
        j0 = run.stages[0].jobs[0]
        j0.log_path.parent.mkdir(parents=True, exist_ok=True)
        j0.log_path.write_bytes(b"the question\r\n")

        with patch.object(runner, "PtySession", _fake_pty_factory({})):
            await start_stage(run, run.stages[1])
        self.assertEqual(run.stages[1].jobs[0].pty.prev_output, "the question")

    async def test_context_cumulative_cleaned_redacted_with_output(self):
        definition = _definition(
            "ctx",
            ["prepare", "ask", "review"],
            [
                ("q", "prepare", ["true"]),
                ("c", "ask", ["true"]),
                ("r", "review", ["true"]),
            ],
        )
        definition.jobs[1].output = "answer.md"
        definition.secrets = ["MY_SECRET"]
        run = build_run(definition)
        q, c, _ = (s.jobs[0] for s in run.stages)
        q.log_path.parent.mkdir(parents=True, exist_ok=True)
        q.log_path.write_bytes(b"\x1b[1;32mwhat?\x1b[0m\r\nspin\rdone token=abc123 hunter22\r\n")
        c.log_path.parent.mkdir(parents=True, exist_ok=True)
        c.log_path.write_bytes(b"TUI garbage\r\n")
        c.work_dir.mkdir(parents=True, exist_ok=True)
        (c.work_dir / "answer.md").write_text("the answer\n")

        with patch.dict(os.environ, {"MY_SECRET": "hunter22"}), patch.object(
            runner, "PtySession", _fake_pty_factory({})
        ):
            await start_stage(run, run.stages[2])

        pty = run.stages[2].jobs[0].pty
        self.assertEqual(pty.extra_env["MY_SECRET"], "hunter22")
        handoff = json.loads(Path(pty.extra_env["CONTEXT"]).read_text())
        self.assertEqual(handoff["version"], 1)
        self.assertEqual(handoff["stage"], "review")
        self.assertEqual(
            handoff["prior_stages"][0]["jobs"][0]["status"], "PENDING"
        )
        self.assertEqual(
            handoff["prior_stages"][0]["jobs"][0]["preview"],
            "what?\ndone token=*** ***",
        )
        self.assertEqual(handoff["prior_stages"][1]["jobs"][0]["output"], "answer.md")
        raw = Path(pty.extra_env["CONTEXT_RAW"]).read_text()
        self.assertEqual(
            raw,
            "[prepare/q]\nwhat?\ndone token=*** ***\n\n[ask/c]\nthe answer\n",
        )
        self.assertEqual(pty.prev_output, "the answer")
        per_job = Path(pty.extra_env["CONTEXT_DIR"]) / "prepare" / "q.log"
        self.assertIn("what?", per_job.read_text())
        # Raw log is untouched.
        self.assertIn(b"hunter22", q.log_path.read_bytes())

    async def test_timeout_freeze_then_resume(self):
        name = "freeze"
        definition = _definition(
            name,
            ["build", "test"],
            [
                ("quick", "build", ["true"]),
                ("blocker", "test", ["read line", "echo got $line"]),
            ],
        )
        run = build_run(definition)
        self._runs.append(run)
        registry.runs[name] = run

        # Large budget; the test drives the timeout deterministically so it
        # fires only once the blocker is actually blocked on its tty read.
        with patch.object(config, "TIMEOUT_SECONDS", 30):
            start_run(run)
            blocker = run.stages[1].jobs[0]
            quick = run.stages[0].jobs[0]
            await _wait_until(
                lambda: blocker.pty is not None
                and blocker.status == JobStatus.RUNNING
            )
            quick_pty = quick.pty

            # Simulate the timer firing: SIGSTOP + task.cancel, PTYs untouched.
            runner._fire_timeout(run)
            with self.assertRaises(asyncio.CancelledError):
                await run.task

            self.assertEqual(run.status, PipelineStatus.TIMEDOUT)
            self.assertEqual(quick.status, JobStatus.SUCCESS)
            self.assertEqual(quick.exit_code, 0)
            self.assertEqual(blocker.status, JobStatus.TIMEDOUT)
            # PTY still open and the process not yet reaped (wait still pending).
            self.assertIsNotNone(blocker.pty._master_fd)
            self.assertIsNone(blocker.pty.exit_code)
            self.assertEqual(run.current_stage_index, 1)

            # Resume: SIGCONT the same process, run continues at stage 2.
            resume(name)
            self.assertEqual(blocker.status, JobStatus.RUNNING)
            blocker.pty.write(b"hello\n")
            await asyncio.wait_for(run.task, timeout=20)

        self.assertEqual(run.status, PipelineStatus.SUCCESS)
        self.assertEqual(blocker.status, JobStatus.SUCCESS)
        self.assertEqual(blocker.exit_code, 0)
        # The prior-SUCCESS stage-1 job was never re-run (same PTY, still 0).
        self.assertIs(quick.pty, quick_pty)
        self.assertEqual(quick.status, JobStatus.SUCCESS)
        self.assertEqual(quick.exit_code, 0)

    async def test_cancel_running_run_kills_pty_and_marks_cancelled(self):
        name = "cancelme"
        definition = _definition(
            name,
            ["build", "deploy"],
            [
                ("sleeper", "build", ["sleep 30"]),
                ("push", "deploy", ["echo should-not-run"]),
            ],
        )
        run = build_run(definition)
        self._runs.append(run)
        registry.runs[name] = run

        with patch.object(config, "TIMEOUT_SECONDS", 30):
            start_run(run)
            sleeper = run.stages[0].jobs[0]
            push = run.stages[1].jobs[0]
            await _wait_until(
                lambda: sleeper.pty is not None
                and sleeper.status == JobStatus.RUNNING
            )

            cancelled = runner.cancel(name)
            self.assertIs(cancelled, run)
            self.assertEqual(run.status, PipelineStatus.CANCELLED)
            # PENDING downstream jobs have their started event released.
            self.assertTrue(push.started.is_set())
            # Process exits promptly after SIGKILL.
            rc = await asyncio.wait_for(sleeper.pty.wait(), timeout=5)
            self.assertNotEqual(rc, 0)
            with self.assertRaises(asyncio.CancelledError):
                await run.task

    async def test_cancel_timedout_run_kills_pty_and_marks_cancelled(self):
        name = "cancel-frozen"
        definition = _definition(
            name,
            ["build"],
            [("sleeper", "build", ["sleep 30"])],
        )
        run = build_run(definition)
        self._runs.append(run)
        registry.runs[name] = run

        with patch.object(config, "TIMEOUT_SECONDS", 30):
            start_run(run)
            sleeper = run.stages[0].jobs[0]
            await _wait_until(
                lambda: sleeper.pty is not None
                and sleeper.status == JobStatus.RUNNING
            )
            runner._fire_timeout(run)
            with self.assertRaises(asyncio.CancelledError):
                await run.task
            self.assertEqual(run.status, PipelineStatus.TIMEDOUT)

            runner.cancel(name)
            self.assertEqual(run.status, PipelineStatus.CANCELLED)
            rc = await asyncio.wait_for(sleeper.pty.wait(), timeout=5)
            self.assertNotEqual(rc, 0)

    async def test_cancel_unknown_or_finished_raises(self):
        with self.assertRaises(runner.CancelError):
            runner.cancel("no-such-pipeline")

        definition = _definition("done-pipe", ["build"], [("ok", "build", ["true"])])
        run = build_run(definition)
        self._runs.append(run)
        registry.runs["done-pipe"] = run
        await asyncio.wait_for(execute_run(run), timeout=10)
        self.assertEqual(run.status, PipelineStatus.SUCCESS)
        with self.assertRaises(runner.CancelError):
            runner.cancel("done-pipe")


if __name__ == "__main__":
    unittest.main()
