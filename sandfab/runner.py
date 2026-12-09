"""The asyncio pipeline-execution engine and its live run state.

`runner.py` owns the mutable run state (`RunState`/`StageState`/`JobState`,
plain dataclasses because they hold live asyncio/PTY handles) and the
orchestration on top of `PtySession`: stage sequencing, parallel jobs within a
stage, skip propagation, the timeout freeze (`SIGSTOP`) and resume (`SIGCONT`),
per-run directory trees, the re-run tree clear, and the best-effort
wait-detection poll. Nothing about the web layer lives here.
"""

import asyncio
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from sandfab import config, context, registry
from sandfab.models import PipelineDef
from sandfab.pty_session import PtySession
from sandfab.states import JobStatus, PipelineStatus

# A job in one of these states is finished for this run segment; await_stage
# never awaits it and start_stage never respawns it.
_TERMINAL = {JobStatus.SUCCESS, JobStatus.FAILED, JobStatus.SKIPPED}


class ResumeError(Exception):
    """Raised when resume is requested for a run that is not TIMEDOUT."""


class CancelError(Exception):
    """Raised when cancel is requested for a run that is not active."""


# Optional state-change hooks (e.g. SSE broadcaster in web.py).
_state_listeners: list = []


def add_state_listener(callback) -> None:
    if callback not in _state_listeners:
        _state_listeners.append(callback)


def remove_state_listener(callback) -> None:
    try:
        _state_listeners.remove(callback)
    except ValueError:
        pass


def notify_state_change() -> None:
    for cb in list(_state_listeners):
        try:
            cb()
        except Exception:
            pass


# -- state -----------------------------------------------------------------


@dataclass
class JobState:
    name: str
    stage: str
    script: list[str]
    work_dir: Path
    log_path: Path
    # None = default inputs (previous stage); see context.job_inputs.
    inputs: list[str] | None = None
    status: JobStatus = JobStatus.PENDING
    pty: PtySession | None = None
    exit_code: int | None = None
    started_at: float | None = None
    finished_at: float | None = None
    # --from-stage: result kept from the previous run, not executed now.
    reused: bool = False
    warnings: list[str] = field(default_factory=list)
    # Why the job failed outside its own exit code (e.g. result.md error).
    error: str | None = None
    # Set when the job's PtySession is created OR when the job reaches a
    # terminal state without starting (skip / run-clear), so a WebSocket
    # waiter blocked on a still-PENDING job is always released.
    started: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class StageState:
    name: str
    jobs: list[JobState]

    @property
    def status(self) -> JobStatus:
        """Derived stage status from its jobs."""
        states = {job.status for job in self.jobs}
        if JobStatus.FAILED in states:
            return JobStatus.FAILED
        if JobStatus.TIMEDOUT in states:
            return JobStatus.TIMEDOUT
        if states == {JobStatus.SKIPPED}:
            return JobStatus.SKIPPED
        if states <= {JobStatus.SUCCESS, JobStatus.SKIPPED}:
            return JobStatus.SUCCESS
        if JobStatus.WAIT in states:
            return JobStatus.WAIT
        if JobStatus.RUNNING in states:
            return JobStatus.RUNNING
        return JobStatus.PENDING


@dataclass
class RunState:
    pipeline_name: str
    stages: list[StageState]
    status: PipelineStatus = PipelineStatus.RUNNING
    started_at: float = 0.0
    timeout_deadline: float = 0.0
    timeout_seconds: int = 0
    current_stage_index: int = 0
    task: asyncio.Task | None = None
    timer: asyncio.Task | None = None
    secrets: list[str] = field(default_factory=list)


def build_run(definition: PipelineDef) -> RunState:
    """Construct a fresh RunState (all jobs PENDING) from a definition."""
    stages: list[StageState] = []
    for stage_name in definition.stages:
        jobs = [
            JobState(
                name=job.name,
                stage=stage_name,
                script=list(job.script),
                inputs=None if job.inputs is None else list(job.inputs),
                work_dir=config.PIPELINE_ROOT
                / definition.name
                / stage_name
                / job.name,
                log_path=config.CONTROL_ROOT
                / definition.name
                / stage_name
                / job.name
                / "console.log",
            )
            for job in definition.jobs
            if job.stage == stage_name
        ]
        stages.append(StageState(name=stage_name, jobs=jobs))
    return RunState(
        pipeline_name=definition.name,
        stages=stages,
        secrets=list(definition.secrets),
        timeout_seconds=definition.timeout or config.TIMEOUT_SECONDS,
    )


# -- per-stage execution ---------------------------------------------------


async def start_stage(run: RunState, stage: StageState) -> None:
    """Spawn every not-yet-started job in the stage. IDEMPOTENT.

    A job that already holds a live PtySession is left untouched, so a resume
    can call this on its in-flight stage to spawn only the jobs a timeout
    caught before they started, without respawning the revived ones. Does not
    await any job's completion.
    """
    secrets_env = {
        secret: os.environ[secret] for secret in run.secrets if secret in os.environ
    }
    for job in stage.jobs:
        if job.pty is not None:
            continue
        job.status = JobStatus.RUNNING
        expected_data = (
            config.PIPELINE_ROOT / run.pipeline_name / job.stage / job.name
        )
        expected_control = (
            config.CONTROL_ROOT / run.pipeline_name / job.stage / job.name
        )
        config.assert_contained(job.work_dir, expected_data)
        config.assert_contained(job.log_path.parent, expected_control)
        job.warnings = []
        job.error = None
        env = {**secrets_env, **context.prepare_job(run, job)}
        session = PtySession(job.script, job.work_dir, job.log_path.parent, env)
        await session.start()
        job.pty = session
        job.started_at = time.time()
        job.started.set()
        notify_state_change()


async def run_job(job: JobState) -> None:
    """Await the job's process exit, finalize its result.md, record status.

    Finalization runs even when the wait is interrupted (cancel), so every
    job that started ends with a result.md.
    """
    try:
        rc = await job.pty.wait()
    finally:
        drain = getattr(job.pty, "drain", None)
        if drain is not None:
            drain()
        _finalize_result(job)
    job.exit_code = rc
    job.finished_at = time.time()
    job.status = (
        JobStatus.SUCCESS if rc == 0 and job.error is None else JobStatus.FAILED
    )
    notify_state_change()


def _finalize_result(job: JobState) -> None:
    try:
        context.finalize_result(job)
    except Exception as exc:  # never leave a silently empty "successful" result
        job.error = str(exc)
        if job.status in (JobStatus.SUCCESS, JobStatus.RUNNING, JobStatus.WAIT):
            job.status = JobStatus.FAILED


async def await_stage(stage: StageState) -> None:
    """Run every non-terminal job of the stage in parallel to completion.

    Awaits only the existing PtySession of each non-terminal job; it never
    creates a PTY and never awaits wait() on a job whose PTY is None.
    """
    await asyncio.gather(
        *(run_job(job) for job in stage.jobs if job.status not in _TERMINAL)
    )


async def execute_run(
    run: RunState, start_index: int = 0, resume_in_flight: bool = False
) -> None:
    """Drive the run's stages from start_index as an asyncio task."""
    previous_failed = False
    try:
        for i in range(start_index, len(run.stages)):
            run.current_stage_index = i
            stage = run.stages[i]

            if previous_failed:
                # Skip propagation (FR-8). Releasing started lets any PENDING
                # WebSocket waiter wake and close (FINDING 1).
                for job in stage.jobs:
                    job.status = JobStatus.SKIPPED
                    job.started.set()
                notify_state_change()
                continue

            # Idempotent: spawns every job on a fresh stage, only the
            # never-started ones on a resume's in-flight stage.
            await start_stage(run, stage)
            await await_stage(stage)

            # A stage succeeds only if every job is SUCCESS.
            if any(job.status is not JobStatus.SUCCESS for job in stage.jobs):
                previous_failed = True

        # Terminal status on normal completion only, guarded so the TIMEDOUT
        # path (set by the timer) is never overwritten (FINDING 2).
        if run.status == PipelineStatus.RUNNING:
            run.status = (
                PipelineStatus.FAILED if previous_failed else PipelineStatus.SUCCESS
            )
            notify_state_change()
    except Exception:
        if run.status == PipelineStatus.RUNNING:
            run.status = PipelineStatus.FAILED
            for stage in run.stages:
                for job in stage.jobs:
                    if job.status in (JobStatus.RUNNING, JobStatus.WAIT):
                        job.status = JobStatus.FAILED
                        job.started.set()
                    elif job.status == JobStatus.PENDING:
                        job.status = JobStatus.SKIPPED
                        job.started.set()
            notify_state_change()
        raise
    finally:
        # Cancel the timer on every exit from the loop, including the
        # timeout-driven CancelledError; a no-op if it already fired (FINDING 4).
        # A timed-out task can finish unwinding after an explicit resume has
        # installed a new task and timer; never cancel that replacement timer.
        if run.timer is not None and (
            run.task is None or asyncio.current_task() is run.task
        ):
            run.timer.cancel()


# -- timeout and resume ----------------------------------------------------


def _fire_timeout(run: RunState) -> None:
    """The timer callback: terminate all active job process groups."""
    if run.status != PipelineStatus.RUNNING:
        return
    run.status = PipelineStatus.TIMEDOUT
    for stage in run.stages:
        for job in stage.jobs:
            if job.status in (JobStatus.RUNNING, JobStatus.WAIT):
                job.status = JobStatus.TIMEDOUT
                if job.pty is not None:
                    # A timeout must not leave a stopped process or descendant
                    # alive.  PtySession.kill targets the complete job group.
                    job.pty.kill()
    if run.task is not None:
        run.task.cancel()
    notify_state_change()


async def _run_timer(run: RunState) -> None:
    """Sleep out the run's budget, then fire the timeout if still RUNNING."""
    await asyncio.sleep(run.timeout_seconds)
    _fire_timeout(run)


def unusable_prior_stages(
    name: str, stages: list[str], run: "RunState | None" = None
) -> list[str]:
    """Earlier stages a --from-stage run cannot reuse.

    A stage is reusable only if its output tree exists and every one of its
    jobs succeeded in the previous run (the live run if given, else the
    persisted run status).
    """
    if run is not None:
        statuses = {
            stage.name: [job.status.value for job in stage.jobs] for stage in run.stages
        }
    else:
        try:
            data = json.loads(
                (config.RUNS_ROOT / f"{name}.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            data = {}
        statuses = {
            stage.get("name"): [job.get("status") for job in stage.get("jobs") or []]
            for stage in data.get("stages") or []
        }
    unusable = []
    for stage in stages:
        jobs = statuses.get(stage) or []
        if not (
            (config.PIPELINE_ROOT / name / stage).is_dir()
            and jobs
            and all(status == JobStatus.SUCCESS.value for status in jobs)
        ):
            unusable.append(stage)
    return unusable


def mark_prior_stages_complete(run: RunState, start_index: int) -> None:
    """Mark every stage before start_index as reused from a prior run.

    Used by a `--from-stage` run: the stages the user is skipping keep their
    on-disk output (so later stages can read it) and are shown as SUCCESS with
    no elapsed time, since they were not executed in this run. Their `started`
    events are set so no waiter blocks on a stage that will never run here.
    """
    for stage in run.stages[:start_index]:
        for job in stage.jobs:
            job.status = JobStatus.SUCCESS
            job.reused = True
            job.started.set()


def start_run(run: RunState, start_index: int = 0) -> RunState:
    """Launch the execute_run task (from start_index) and its timeout timer."""
    run.started_at = time.time()
    run.timeout_deadline = run.started_at + config.TIMEOUT_SECONDS
    run.current_stage_index = start_index
    run.task = asyncio.ensure_future(execute_run(run, start_index=start_index))
    run.timer = asyncio.ensure_future(_run_timer(run))
    return run


def resume(name: str) -> RunState:
    """Resume a TIMEDOUT run on a fresh timeout budget (FR-25, FINDING 4)."""
    run = registry.runs.get(name)
    if run is None or run.status != PipelineStatus.TIMEDOUT:
        raise ResumeError(f"pipeline '{name}' is not resumable")

    for stage in run.stages:
        for job in stage.jobs:
            if job.status == JobStatus.TIMEDOUT:
                if job.pty is not None:
                    # Timed-out processes were killed. Recreate the PTY on
                    # resume rather than attempting to continue a dead tree.
                    job.pty.close()
                    job.pty = None
                job.status = JobStatus.RUNNING

    if run.timer is not None:
        run.timer.cancel()
    run.status = PipelineStatus.RUNNING
    run.started_at = time.time()
    run.timeout_deadline = run.started_at + config.TIMEOUT_SECONDS
    run.timer = asyncio.ensure_future(_run_timer(run))
    run.task = asyncio.ensure_future(
        execute_run(
            run, start_index=run.current_stage_index, resume_in_flight=True
        )
    )
    notify_state_change()
    return run


def cancel(name: str) -> RunState:
    """Cancel an active (RUNNING or TIMEDOUT) run in-process."""
    run = registry.runs.get(name)
    if run is None or run.status not in (
        PipelineStatus.RUNNING,
        PipelineStatus.TIMEDOUT,
    ):
        raise CancelError(f"pipeline '{name}' is not active")

    run.status = PipelineStatus.CANCELLED
    if run.timer is not None:
        run.timer.cancel()

    now = time.time()
    for stage in run.stages:
        for job in stage.jobs:
            if job.status in (
                JobStatus.RUNNING,
                JobStatus.WAIT,
                JobStatus.TIMEDOUT,
            ):
                if job.pty is not None:
                    job.pty.kill()
                job.status = JobStatus.FAILED
                job.finished_at = now
            elif job.status == JobStatus.PENDING:
                job.status = JobStatus.SKIPPED
                job.started.set()

    if run.task is not None:
        run.task.cancel()
    notify_state_change()
    return run


# -- re-run tree clear -----------------------------------------------------


def _clear_tree(target: Path, expected: Path) -> None:
    safe = config.assert_contained(target, expected)
    if safe.exists():
        shutil.rmtree(safe)


def clear_run(run: RunState) -> None:
    """Teardown for a confirmed re-run: close PTYs, delete trees, wake waiters.

    Invoked by the 'clear' decision from registry. Each delete target is passed
    through assert_contained against its intended path before removal, and any
    job still PENDING with pty is None has its started event set so a PENDING
    WebSocket waiter is released with the run cleared (FINDING 1).
    """
    for stage in run.stages:
        for job in stage.jobs:
            if job.pty is not None:
                job.pty.close()

    _clear_tree(
        config.PIPELINE_ROOT / run.pipeline_name,
        config.PIPELINE_ROOT / run.pipeline_name,
    )
    _clear_tree(
        config.CONTROL_ROOT / run.pipeline_name,
        config.CONTROL_ROOT / run.pipeline_name,
    )

    for stage in run.stages:
        for job in stage.jobs:
            if job.status == JobStatus.PENDING and job.pty is None:
                job.started.set()


def clear_stage_trees(name: str, stages: list[str]) -> None:
    """Remove only the selected stages' data and control trees."""
    for stage_name in stages:
        for root in (config.PIPELINE_ROOT, config.CONTROL_ROOT):
            target = root / name / stage_name
            _clear_tree(target, target)


def clear_run_from_stage(run: RunState, start_index: int) -> None:
    """Release an old run and clear data from start_index onward."""
    for stage in run.stages:
        for job in stage.jobs:
            if job.pty is not None:
                job.pty.close()
            job.started.set()
    clear_stage_trees(
        run.pipeline_name,
        [stage.name for stage in run.stages[start_index:]],
    )


# -- wait-detection poll ---------------------------------------------------


def poll_wait_states(run: RunState) -> None:
    """One wait-detection pass over a run (design 'Wait-detection', FINDING 4).

    Scans only jobs currently RUNNING or WAIT: sets WAIT when the heuristic
    detects a tty read-wait and reverts to RUNNING when it does not. Never
    changes a PENDING, TIMEDOUT, SUCCESS, FAILED, or SKIPPED job.
    """
    for stage in run.stages:
        for job in stage.jobs:
            if job.status not in (JobStatus.RUNNING, JobStatus.WAIT):
                continue
            if job.pty is None:
                continue
            waiting = job.pty.is_waiting_on_input()
            if waiting and job.status == JobStatus.RUNNING:
                job.status = JobStatus.WAIT
                notify_state_change()
            elif not waiting and job.status == JobStatus.WAIT:
                job.status = JobStatus.RUNNING
                notify_state_change()


async def wait_detection_loop(interval: float = 1.0) -> None:
    """Background task: poll every registered run roughly once a second."""
    while True:
        for run in list(registry.runs.values()):
            poll_wait_states(run)
        await asyncio.sleep(interval)
