"""The asyncio pipeline-execution engine and its live run state.

`runner.py` owns the mutable run state (`RunState`/`StageState`/`JobState`,
plain dataclasses because they hold live asyncio/PTY handles) and the
orchestration on top of `PtySession`: stage sequencing, parallel jobs within a
stage, skip propagation, the timeout freeze (`SIGSTOP`) and resume (`SIGCONT`),
per-run directory trees, the re-run tree clear, and the best-effort
wait-detection poll. Nothing about the web layer lives here.
"""

import asyncio
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from sandfab import config, registry
from sandfab.models import PipelineDef
from sandfab.pty_session import PtySession
from sandfab.states import JobStatus, PipelineStatus

# A job in one of these states is finished for this run segment; await_stage
# never awaits it and start_stage never respawns it.
_TERMINAL = {JobStatus.SUCCESS, JobStatus.FAILED, JobStatus.SKIPPED}


class ResumeError(Exception):
    """Raised when resume is requested for a run that is not TIMEDOUT."""


# -- state -----------------------------------------------------------------


@dataclass
class JobState:
    name: str
    stage: str
    script: list[str]
    work_dir: Path
    log_path: Path
    status: JobStatus = JobStatus.PENDING
    pty: PtySession | None = None
    exit_code: int | None = None
    started_at: float | None = None
    finished_at: float | None = None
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
    current_stage_index: int = 0
    task: asyncio.Task | None = None
    timer: asyncio.Task | None = None


def build_run(definition: PipelineDef) -> RunState:
    """Construct a fresh RunState (all jobs PENDING) from a definition."""
    stages: list[StageState] = []
    for stage_name in definition.stages:
        jobs = [
            JobState(
                name=job.name,
                stage=stage_name,
                script=list(job.script),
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
    return RunState(pipeline_name=definition.name, stages=stages)


# -- per-stage execution ---------------------------------------------------


# Cap on the PREV env var so a large upstream log cannot blow the child's
# argv+env budget; the tail is kept (most recent output).
_PREV_MAX_BYTES = 64 * 1024


def _prev_stage_output(run: RunState, stage_index: int) -> str:
    """Combined console output of the stage immediately before stage_index.

    Empty for the first stage. For a multi-job prior stage the jobs' logs are
    joined in order. CR/LF is normalized, the result is trimmed, and only the
    last _PREV_MAX_BYTES are kept.
    """
    if stage_index <= 0:
        return ""
    parts: list[str] = []
    for job in run.stages[stage_index - 1].jobs:
        try:
            raw = job.log_path.read_bytes()
        except OSError:
            continue
        parts.append(raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", ""))
    combined = "\n".join(p for p in parts if p).strip()
    if len(combined) > _PREV_MAX_BYTES:
        combined = combined[-_PREV_MAX_BYTES:]
    return combined


async def start_stage(run: RunState, stage: StageState) -> None:
    """Spawn every not-yet-started job in the stage. IDEMPOTENT.

    A job that already holds a live PtySession is left untouched, so a resume
    can call this on its in-flight stage to spawn only the jobs a timeout
    caught before they started, without respawning the revived ones. Does not
    await any job's completion.
    """
    stage_index = next(i for i, s in enumerate(run.stages) if s is stage)
    prev_output = _prev_stage_output(run, stage_index)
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
        session = PtySession(job.script, job.work_dir, job.log_path.parent, prev_output)
        await session.start()
        job.pty = session
        job.started_at = time.time()
        job.started.set()


async def run_job(job: JobState) -> None:
    """Await the job's process exit and record its terminal status."""
    rc = await job.pty.wait()
    job.exit_code = rc
    job.finished_at = time.time()
    job.status = JobStatus.SUCCESS if rc == 0 else JobStatus.FAILED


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
    finally:
        # Cancel the timer on every exit from the loop, including the
        # timeout-driven CancelledError; a no-op if it already fired (FINDING 4).
        if run.timer is not None:
            run.timer.cancel()


# -- timeout and resume ----------------------------------------------------


def _fire_timeout(run: RunState) -> None:
    """The timer callback: freeze the run and cancel its task.

    Leaves every PTY, its reader, and its _reap task in place; the only unwind
    is run.task.cancel(), whose CancelledError must propagate through
    gather -> run_job -> execute_run without touching any PTY.
    """
    if run.status != PipelineStatus.RUNNING:
        return
    run.status = PipelineStatus.TIMEDOUT
    for stage in run.stages:
        for job in stage.jobs:
            if job.status in (JobStatus.RUNNING, JobStatus.WAIT):
                job.status = JobStatus.TIMEDOUT
                if job.pty is not None:
                    job.pty.stop()  # SIGSTOP, PTY + reader left in place
    if run.task is not None:
        run.task.cancel()


async def _run_timer(run: RunState) -> None:
    """Sleep out the run's budget, then fire the timeout if still RUNNING."""
    await asyncio.sleep(config.TIMEOUT_SECONDS)
    _fire_timeout(run)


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
                    job.pty.cont()  # SIGCONT; same process continues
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
            elif not waiting and job.status == JobStatus.WAIT:
                job.status = JobStatus.RUNNING


async def wait_detection_loop(interval: float = 1.0) -> None:
    """Background task: poll every registered run roughly once a second."""
    while True:
        for run in list(registry.runs.values()):
            poll_wait_states(run)
        await asyncio.sleep(interval)
