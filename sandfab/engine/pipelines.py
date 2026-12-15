"""One owner for manual and scheduled pipeline operations within a dashboard."""

import asyncio
import logging
from collections.abc import Callable

from sandfab.engine import runner
from sandfab.models import PipelineDef, PipelineDefError
from sandfab.states import PipelineStatus
from sandfab.storage import definitions, runs, workspace

ATTEMPT_LIMIT = 3
ACTIVE = (PipelineStatus.RUNNING, PipelineStatus.TIMEDOUT)


class Conflict(Exception):
    pass


class StartConflict(Conflict):
    def __init__(self, message, needs_confirm=False):
        super().__init__(message)
        self.needs_confirm = needs_confirm


class ScheduleExhausted(Exception):
    pass


class Pipelines:
    def __init__(self, notify: Callable[[], None]):
        self.live: dict[str, runner.RunState] = {}
        self.notify = notify

    def _changed(self, run: runner.RunState):
        if self.live.get(run.pipeline_name) is run:
            try:
                runs.save(run)
            except OSError:
                logging.getLogger(__name__).exception(
                    "Cannot update status for %s", run.pipeline_name
                )
            self.notify()

    def create(self, definition: PipelineDef):
        if definitions.path_for(definition.name).exists():
            raise Conflict(f"pipeline '{definition.name}' already exists")
        definitions.save(definition)
        self.notify()
        return definition

    def duplicate(self, name: str, target: str | None):
        source = definitions.load(name)
        if target is None:
            target = f"{name}-copy"
            i = 2
            while definitions.path_for(target).exists():
                target = f"{name}-copy-{i}"
                i += 1
        # A copy should never start automatically.
        return self.create(
            PipelineDef(
                name=target.strip(),
                stages=source.stages,
                jobs=source.jobs,
                secrets=source.secrets,
                timeout=source.timeout,
            )
        )

    def _require_idle(self, name, action):
        run = self.live.get(name)
        if run and run.status in ACTIVE:
            raise Conflict(
                f"cannot {action} active pipeline '{name}' ({run.status.value})"
            )

    def _remove(self, name):
        previous = self.live.pop(name, None)
        if previous:
            previous.close()
        workspace.clear(name)
        definitions.path_for(name).unlink(missing_ok=True)
        runs.remove(name)

    def delete(self, name):
        if not definitions.path_for(name).is_file():
            raise definitions.MissingDefinition(f"pipeline '{name}' not found")
        self._require_idle(name, "delete")
        self._remove(name)
        self.notify()

    def update(self, name, definition, override=False):
        definitions.load(name)
        rename = definition.name != name
        if rename:
            self._require_idle(name, "rename")
            if definitions.path_for(definition.name).exists():
                raise Conflict(f"pipeline '{definition.name}' already exists")
        exhausted = (
            definition.schedule
            and definition.schedule.enabled
            and runs.attempts(name) >= ATTEMPT_LIMIT
        )
        if exhausted and not override:
            raise ScheduleExhausted(
                "schedule exhausted; authenticated owner override required"
            )
        definitions.save(definition)
        if rename:
            self._remove(name)
        elif exhausted:
            runs.set_attempts(name, 0)
        self.notify()
        return definition

    def start(
        self,
        definition: PipelineDef,
        *,
        confirm=False,
        from_stage=None,
        scheduled=False,
    ):
        name = definition.name
        previous = self.live.get(name)
        if previous and previous.status in ACTIVE:
            raise StartConflict(f"pipeline '{name}' already has an active run")
        if from_stage is not None and from_stage not in definition.stages:
            raise PipelineDefError(f"stage '{from_stage}' is not in pipeline '{name}'")
        index = definition.stages.index(from_stage) if from_stage is not None else 0
        if index:
            invalid = runner.unusable_prior_stages(
                name, definition.stages[:index], previous
            )
            if invalid:
                raise Conflict(
                    f"cannot resume at '{from_stage}': earlier stage(s) {', '.join(invalid)} did not succeed or have no prior output"
                )
        if (
            not scheduled
            and not confirm
            and (previous or index or workspace.has_output(name) or runs.restore(name))
        ):
            raise StartConflict(
                f"pipeline '{name}' has a finished run; confirm to clear and re-run",
                True,
            )

        run = runner.build_run(definition)
        if index:
            runner.mark_prior_stages_complete(run, index)
        attempts = runs.attempts(name) + 1 if scheduled else 0
        disable = scheduled and attempts >= ATTEMPT_LIMIT
        metadata = [runs.path_for(name), runs.schedule_path(name)]
        if disable:
            metadata.append(definitions.path_for(name))
        stages = definition.stages[index:] if index else None
        with workspace.prepare_run(name, stages, metadata):
            runs.set_attempts(name, attempts)
            runs.save(run)
            if disable:
                updated = definition.model_copy(deep=True)
                updated.schedule.enabled = False
                definitions.save(updated)
            runner.start_run(run, start_index=index)
        self.live[name] = run
        run.on_change = self._changed
        if previous:
            previous.close()
        self.notify()
        return run

    def cancel(self, name):
        return runner.cancel(self.live.get(name))

    def resume(self, name):
        return runner.resume(self.live.get(name))

    async def poll(self):
        while True:
            for run in self.live.values():
                if run.status == PipelineStatus.RUNNING:
                    runner.poll_wait_states(run)
            await asyncio.sleep(0.5)

    async def close(self):
        tasks = []
        for run in self.live.values():
            if run.status in ACTIVE:
                runner.cancel(run)
            tasks.extend(t for t in (run.timer, run.task) if t)
        await asyncio.gather(*tasks, return_exceptions=True)
        for run in self.live.values():
            run.close()
        self.live.clear()
