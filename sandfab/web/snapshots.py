from sandfab.engine import handoff
from sandfab.models import (
    PipelineDef,
)
from sandfab.states import JobStatus, PipelineStatus
from sandfab.storage import definitions, runs, workspace


def run_data(pipelines, name):
    live = pipelines.live.get(name)
    return runs.snapshot(live) if live else runs.restore(name) or {}


def job_details(data, stage, job):
    return next(
        (
            item
            for group in data.get("stages", [])
            if group["name"] == stage
            for item in group["jobs"]
            if item["name"] == job
        ),
        {},
    )


def summary(pipelines, defn: PipelineDef) -> dict:
    data = run_data(pipelines, defn.name)
    status = data.get("status", "IDLE")
    is_active = status in (PipelineStatus.RUNNING, PipelineStatus.TIMEDOUT)
    stages_out = []
    has_wait = False
    completed_stages = 0
    stages = data.get("stages") or [
        {
            "name": stage,
            "jobs": [{"name": j.name} for j in defn.jobs if j.stage == stage],
        }
        for stage in defn.stages
    ]
    for stage in stages:
        stage_status = stage.get("status", JobStatus.PENDING.value)
        if stage_status == JobStatus.SUCCESS:
            completed_stages += 1
        jobs = []
        for job in stage.get("jobs", []):
            key = (defn.name, stage["name"], job["name"])
            work_dir = workspace.job_dir(*key)
            job_status = job.get("status", JobStatus.PENDING.value)
            has_wait |= job_status == JobStatus.WAIT
            jobs.append(
                {
                    "name": job["name"],
                    "status": job_status,
                    "exit_code": job.get("exit_code"),
                    "work_dir": str(work_dir),
                    "has_log": workspace.log_path(*key).is_file(),
                    "has_result": (work_dir / handoff.RESULT_NAME).is_file(),
                    "reused": job.get("reused", False),
                    "warnings": job.get("warnings", []),
                    "error": job.get("error"),
                }
            )
        stages_out.append({"name": stage["name"], "status": stage_status, "jobs": jobs})

    return {
        "name": defn.name,
        "status": status,
        "is_active": is_active,
        "is_scheduled": bool(defn.schedule and defn.schedule.enabled),
        "schedule": (
            defn.schedule.model_dump(exclude_none=True)
            if defn.schedule is not None
            else None
        ),
        "has_wait": has_wait,
        "stage_count": len(stages_out),
        "job_count": sum(len(s["jobs"]) for s in stages_out),
        "completed_stages": completed_stages,
        "stages": stages_out,
    }


def _normalize_status_filter(status_filter: str) -> str:
    norm = status_filter.strip().upper()
    if norm == "PAUSED":
        return PipelineStatus.TIMEDOUT.value
    if norm == "PASSED":
        return PipelineStatus.SUCCESS.value
    return norm


def snapshot(
    pipelines,
    q: str = "",
    status: str = "",
    sort: str = "name",
    order: str = "asc",
) -> dict:
    all_summaries = [summary(pipelines, d) for d in definitions.list_all()]

    kpis = {
        "total": len(all_summaries),
        "running": sum(1 for p in all_summaries if p["status"] == "RUNNING"),
        "paused": sum(1 for p in all_summaries if p["status"] == "TIMEDOUT"),
        "failed": sum(1 for p in all_summaries if p["status"] == "FAILED"),
        "passed": sum(1 for p in all_summaries if p["status"] == "SUCCESS"),
        "idle": sum(1 for p in all_summaries if p["status"] == "IDLE"),
        "cancelled": sum(1 for p in all_summaries if p["status"] == "CANCELLED"),
    }

    filtered = all_summaries
    q_clean = q.strip().lower()
    if q_clean:
        filtered = [p for p in filtered if q_clean in p["name"].lower()]

    if status and status.strip().lower() != "all":
        target_status = _normalize_status_filter(status)
        filtered = [p for p in filtered if p["status"] == target_status]

    reverse = order.strip().lower() == "desc"
    sort_key = sort.strip().lower()
    if sort_key == "status":
        filtered.sort(key=lambda p: (p["status"], p["name"].lower()), reverse=reverse)
    else:
        filtered.sort(key=lambda p: p["name"].lower(), reverse=reverse)

    return {"kpis": kpis, "pipelines": filtered}
