"""Latest run snapshots and schedule counters. Restore only when no live run exists."""

import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from sandfab import config
from sandfab.states import JobStatus, PipelineStatus

if TYPE_CHECKING:
    from sandfab.engine.runner import RunState
logger = logging.getLogger(__name__)


def path_for(name: str) -> Path:
    return config.RUNS_ROOT / f"{name}.json"


def snapshot(run: "RunState") -> dict:
    """The durable subset of live state, also used to render active jobs."""
    return {
        "name": run.pipeline_name,
        "status": run.status.value,
        "stages": [
            {
                "name": stage.name,
                "status": stage.status.value,
                "jobs": [
                    {
                        "name": job.name,
                        "status": job.status.value,
                        "reused": job.reused,
                        "exit_code": job.exit_code,
                        "warnings": list(job.warnings),
                        "error": job.error,
                    }
                    for job in stage.jobs
                ],
            }
            for stage in run.stages
        ],
    }


def save(run: "RunState") -> None:
    path = path_for(run.pipeline_name)
    config.RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    data = {**snapshot(run), "updated": time.time()}
    tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def restore(name: str) -> dict | None:
    try:
        data = json.loads(path_for(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # A previous web server process died while this run was active: reconcile
    # it to ORPHANED so it isn't stuck as phantom RUNNING after restart.
    if data.get("status") in (
        PipelineStatus.RUNNING.value,
        PipelineStatus.TIMEDOUT.value,
    ):
        for stage in data.get("stages") or []:
            for entry in [stage, *(stage.get("jobs") or [])]:
                if entry.get("status") in (
                    JobStatus.RUNNING,
                    JobStatus.WAIT,
                    JobStatus.TIMEDOUT,
                ):
                    entry["status"] = JobStatus.FAILED.value
        data["status"] = PipelineStatus.ORPHANED.value
        data["updated"] = time.time()
        try:
            path = path_for(name)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.exception("Could not reconcile %s", path)
    return data


def schedule_path(name: str) -> Path:
    return config.CONTROL_ROOT / "schedules" / f"{name}.json"


def attempts(name: str) -> int:
    try:
        return int(json.loads(schedule_path(name).read_text())["attempts"])
    except (OSError, ValueError, TypeError, KeyError):
        return 0


def set_attempts(name: str, count: int) -> None:
    path = schedule_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"attempts": count}) + "\n")
    os.replace(tmp, path)


def remove(name: str) -> None:
    path_for(name).unlink(missing_ok=True)
    schedule_path(name).unlink(missing_ok=True)
