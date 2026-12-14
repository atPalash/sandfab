"""Lifecycle behavior shared by HTTP requests and UTC cron ticks."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandfab import config
from sandfab.engine.pipelines import Pipelines, ScheduleExhausted, StartConflict
from sandfab.engine.scheduler import Scheduler
from sandfab.models import JobDef, PipelineDef, ScheduleDef
from sandfab.states import PipelineStatus
from sandfab.storage import definitions, runs


class PipelineTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        control = root / ".sandfab"
        paths = patch.multiple(
            config,
            WORK_ROOT=root,
            CONTROL_ROOT=control,
            DEFINITIONS_ROOT=root / "definitions",
            RUNS_ROOT=control / "runs",
            PIPELINE_ROOT=root / "pipeline",
        )
        paths.start()
        self.addCleanup(paths.stop)
        self.manager = Pipelines(lambda: None)
        self.addAsyncCleanup(self.manager.close)
        self.definition = self.manager.create(
            PipelineDef(
                name="demo",
                stages=["build"],
                jobs=[JobDef(name="compile", stage="build", script=["echo ready"])],
                schedule=ScheduleDef(cron="* * * * *", enabled=True),
            )
        )

    async def test_confirmation_and_cleanup_survive_restart(self):
        run = self.manager.start(self.definition)
        await run.task
        marker = run.stages[0].jobs[0].work_dir / "old-file"
        marker.touch()
        await self.manager.close()
        with self.assertRaises(StartConflict) as error:
            self.manager.start(self.definition)
        self.assertTrue(error.exception.needs_confirm)
        self.assertTrue(marker.exists())
        rerun = self.manager.start(self.definition, confirm=True)
        self.assertFalse(marker.exists())
        await rerun.task
        self.assertEqual(rerun.status, PipelineStatus.SUCCESS)

    async def test_busy_manual_run_blocks_cron_and_confirmed_rerun(self):
        scheduler = Scheduler(self.manager)
        scheduler.tick(0)
        run = self.manager.start(self.definition)
        with self.assertRaises(StartConflict) as error:
            self.manager.start(self.definition, confirm=True)
        self.assertFalse(error.exception.needs_confirm)
        scheduler.tick(60)
        self.assertIs(self.manager.live["demo"], run)
        self.assertEqual(runs.attempts("demo"), 0)
        await run.task

    async def test_three_scheduled_starts_disable_schedule_until_override(self):
        scheduler = Scheduler(self.manager)
        scheduler.tick(0)
        for i in range(1, 4):
            scheduler.tick(60 * i)
            await self.manager.live["demo"].task
            self.assertEqual(runs.attempts("demo"), i)
        self.assertFalse(definitions.load("demo").schedule.enabled)
        with self.assertRaises(ScheduleExhausted):
            self.manager.update("demo", self.definition)
        self.manager.update("demo", self.definition, override=True)
        self.assertEqual(runs.attempts("demo"), 0)
        self.assertTrue(definitions.load("demo").schedule.enabled)

    async def test_changed_cron_replaces_deadline(self):
        scheduler = Scheduler(self.manager)
        scheduler.tick(0)
        self.definition.schedule.cron = "*/5 * * * *"
        self.manager.update("demo", self.definition)
        scheduler.tick(30)
        scheduler.tick(60)
        self.assertFalse(self.manager.live)
        scheduler.tick(300)
        await self.manager.live["demo"].task

    async def test_one_run_cannot_clear_or_rewrite_another_snapshot(self):
        await self.manager.start(self.definition).task
        before = runs.path_for("demo").read_bytes()
        for name in ("runs", "schedules"):
            copy = self.manager.duplicate("demo", name)
            await self.manager.start(copy).task
            self.manager.delete(name)
        self.assertEqual(runs.path_for("demo").read_bytes(), before)
        self.assertTrue(runs.schedule_path("demo").is_file())

    async def test_failed_rerun_preserves_previous_run(self):
        previous = self.manager.start(self.definition)
        await previous.task
        job = previous.stages[0].jobs[0]
        paths = [
            job.work_dir / "result.md",
            job.log_path,
            runs.path_for("demo"),
            runs.schedule_path("demo"),
        ]
        expected = [path.read_bytes() for path in paths]
        for failure in ("set_attempts", "save"):
            with (
                self.subTest(failure=failure),
                patch.object(runs, failure, side_effect=OSError("disk full")),
            ):
                with self.assertRaises(OSError):
                    self.manager.start(self.definition, confirm=True)
                self.assertIs(self.manager.live["demo"], previous)
                self.assertEqual([path.read_bytes() for path in paths], expected)

    async def test_unreachable_schedule_does_not_block_other_pipelines(self):
        invalid = self.definition.model_copy(deep=True)
        invalid.name = "bad-date"
        invalid.schedule.cron = "0 0 31 2 *"
        definitions.save(invalid)
        scheduler = Scheduler(self.manager)
        scheduler.tick(0)
        scheduler.tick(60)
        await self.manager.live["demo"].task
        self.assertEqual(self.manager.live["demo"].status, PipelineStatus.SUCCESS)
        self.assertNotIn("bad-date", self.manager.live)

    async def test_failed_third_attempt_restores_schedule_and_other_pipelines_run(self):
        scheduler = Scheduler(self.manager)
        scheduler.tick(0)
        for now in (60, 120):
            scheduler.tick(now)
            await self.manager.live["demo"].task
        other = self.definition.model_copy(deep=True)
        other.name = "other"
        self.manager.create(other)
        scheduler.tick(121)
        old = self.manager.live["demo"]
        with (
            self.assertLogs("sandfab.engine.scheduler", level="ERROR"),
            patch.object(definitions, "save", side_effect=OSError("disk full")),
        ):
            scheduler.tick(180)
        self.assertIs(self.manager.live["demo"], old)
        self.assertTrue(definitions.load("demo").schedule.enabled)
        self.assertEqual(runs.attempts("demo"), 2)
        await self.manager.live["other"].task
        self.assertEqual(self.manager.live["other"].status, PipelineStatus.SUCCESS)

    async def test_partial_rerun_rollback_preserves_both_stages(self):
        definition = self.definition
        definition.stages.append("test")
        definition.jobs.append(
            JobDef(name="check", stage="test", script=["echo checked"])
        )
        self.manager.update("demo", definition)
        previous = self.manager.start(definition)
        await previous.task
        files = [stage.jobs[0].work_dir / "result.md" for stage in previous.stages]
        with (
            patch(
                "sandfab.engine.runner.start_run", side_effect=OSError("cannot start")
            ),
            self.assertRaises(OSError),
        ):
            self.manager.start(definition, from_stage="test", confirm=True)
        self.assertEqual(
            [path.read_text().strip() for path in files], ["ready", "checked"]
        )
        self.assertEqual(runs.restore("demo")["status"], "SUCCESS")
