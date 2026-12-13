"""FastAPI web server and REST/SSE/WebSocket API for the Sandfab dashboard."""

import asyncio
import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import yaml
from croniter import croniter
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from sandfab import config, context, registry, runner
from sandfab.models import (
    JobDef,
    PipelineDef,
    PipelineDefError,
    ScheduleDef,
    is_safe_name,
    load_pipeline_yaml,
    parse_pipeline_yaml_text,
    validate_pipeline_def,
)
from sandfab.shell_session import ShellManager
from sandfab.states import JobStatus, PipelineStatus

_STATIC_DIR = Path(__file__).resolve().parent / "static"


class RunRequest(BaseModel):
    confirm: bool = False
    from_stage: str | None = None


def _schedule_state_path(name: str) -> Path:
    return config.CONTROL_ROOT / "schedules" / f"{name}.json"


def _schedule_attempts(name: str) -> int:
    if name not in registry.scheduled_attempts:
        try:
            data = json.loads(_schedule_state_path(name).read_text(encoding="utf-8"))
            registry.scheduled_attempts[name] = int(data.get("attempts", 0))
        except (OSError, ValueError, TypeError):
            registry.scheduled_attempts[name] = 0
    return registry.scheduled_attempts[name]


def _set_schedule_attempts(name: str, attempts: int) -> None:
    attempts = max(0, attempts)
    registry.scheduled_attempts[name] = attempts
    path = _schedule_state_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"attempts": attempts}) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _authorized_schedule_override(request: Request) -> bool:
    """Require the configured owner token for re-enabling an exhausted schedule."""
    expected = os.environ.get("SANDFAB_SCHEDULE_OVERRIDE_TOKEN")
    supplied = request.headers.get("authorization", "")
    return bool(
        expected
        and supplied.startswith("Bearer ")
        and hmac.compare_digest(supplied[7:], expected)
    )


class DuplicateRequest(BaseModel):
    name: str | None = None


class TerminalCreateRequest(BaseModel):
    name: str | None = None


class TerminalRenameRequest(BaseModel):
    name: str


def _is_same_origin(websocket: WebSocket) -> bool:
    """Reject cross-origin browser WebSocket handshakes to protect local shells."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    host = websocket.headers.get("host")
    if not host:
        return False
    parsed = urlparse(origin)
    return parsed.netloc.lower() == host.lower()


class PipelinePayload(BaseModel):
    name: str
    stages: list[str]
    jobs: list[JobDef]
    secrets: list[str] = []
    timeout: int | None = None
    schedule: ScheduleDef | None = None


class YamlValidateRequest(BaseModel):
    yaml: str


# -- definition storage helpers --------------------------------------------

def _def_path(name: str) -> Path:
    if not is_safe_name(name):
        raise HTTPException(status_code=422, detail=f"invalid pipeline name '{name}'")
    candidate = config.DEFINITIONS_ROOT / f"{name}.yml"
    try:
        return config.assert_contained(candidate, candidate)
    except config.PathSafetyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _load_definition(name: str) -> PipelineDef:
    path = _def_path(name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"pipeline '{name}' not found")
    try:
        return load_pipeline_yaml(path)
    except PipelineDefError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _list_definitions() -> list[PipelineDef]:
    if not config.DEFINITIONS_ROOT.is_dir():
        return []
    result: list[PipelineDef] = []
    for path in sorted(config.DEFINITIONS_ROOT.glob("*.yml")):
        try:
            defn = load_pipeline_yaml(path)
        except (PipelineDefError, OSError):
            continue
        result.append(defn)
    return result


def _definition_to_data(definition: PipelineDef) -> dict:
    data = {
        "name": definition.name,
        "stages": list(definition.stages),
        "jobs": [
            {
                "name": job.name,
                "stage": job.stage,
                "script": list(job.script),
                **({"inputs": list(job.inputs)} if job.inputs is not None else {}),
            }
            for job in definition.jobs
        ],
    }
    if definition.secrets:
        data["secrets"] = list(definition.secrets)
    if definition.timeout is not None:
        data["timeout"] = definition.timeout
    if definition.schedule is not None:
        data["schedule"] = definition.schedule.dict(exclude_none=True)
    return data


def _definition_to_json(definition: PipelineDef) -> dict:
    return {
        "name": definition.name,
        "stages": list(definition.stages),
        "jobs": [
            {
                "name": j.name,
                "stage": j.stage,
                "script": list(j.script),
                "inputs": None if j.inputs is None else list(j.inputs),
            }
            for j in definition.jobs
        ],
        "secrets": list(definition.secrets),
        "timeout": definition.timeout,
        "schedule": (
            definition.schedule.dict(exclude_none=True)
            if definition.schedule is not None else None
        ),
    }


def _save_definition_atomic(definition: PipelineDef) -> Path:
    path = _def_path(definition.name)
    config.DEFINITIONS_ROOT.mkdir(parents=True, exist_ok=True)
    data = _definition_to_data(definition)
    tmp = path.with_suffix(".yml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)
    registry.definitions[definition.name] = definition
    runner.notify_state_change()
    return path


def _validate_payload(payload: PipelinePayload) -> PipelineDef:
    try:
        defn = PipelineDef(
            name=payload.name,
            stages=payload.stages,
            jobs=payload.jobs,
            secrets=payload.secrets,
            timeout=payload.timeout,
            schedule=payload.schedule,
        )
        return validate_pipeline_def(defn)
    except PipelineDefError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# -- persisted run status sync (shared with CLI) ---------------------------


def _status_path(name: str) -> Path:
    return config.RUNS_ROOT / f"{name}.json"


def _persist_run_status(run: runner.RunState) -> None:
    try:
        config.RUNS_ROOT.mkdir(parents=True, exist_ok=True)
        path = _status_path(run.pipeline_name)
        tmp = path.with_suffix(".tmp")
        data = {
            "name": run.pipeline_name,
            "status": run.status.value,
            "session": "web",
            "updated": time.time(),
            "stages": [
                {
                    "name": stage.name,
                    "status": stage.status.value,
                    "jobs": [
                        {
                            "name": job.name,
                            "status": job.status.value,
                            "reused": job.reused,
                        }
                        for job in stage.jobs
                    ],
                }
                for stage in run.stages
            ],
        }
        tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_persisted_status(name: str) -> dict | None:
    try:
        data = json.loads(_status_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # A previous web server process died while this run was active: reconcile
    # it to ORPHANED so it isn't stuck as phantom RUNNING after restart.
    if (
        data.get("session") == "web"
        and data.get("status") in (PipelineStatus.RUNNING.value, PipelineStatus.TIMEDOUT.value)
        and name not in registry.runs
    ):
        reconciled_stages = []
        for st in data.get("stages") or []:
            st_status = st.get("status", JobStatus.PENDING.value)
            if st_status in (JobStatus.RUNNING.value, JobStatus.WAIT.value, JobStatus.TIMEDOUT.value):
                st_status = JobStatus.FAILED.value
            reconciled_jobs = []
            for jb in st.get("jobs") or []:
                j_status = jb.get("status", JobStatus.PENDING.value)
                if j_status in (JobStatus.RUNNING.value, JobStatus.WAIT.value, JobStatus.TIMEDOUT.value):
                    j_status = JobStatus.FAILED.value
                reconciled_jobs.append({"name": jb["name"], "status": j_status})
            reconciled_stages.append({"name": st["name"], "status": st_status, "jobs": reconciled_jobs})
        data = {
            **data,
            "status": PipelineStatus.ORPHANED.value,
            "updated": time.time(),
            "stages": reconciled_stages,
        }
        try:
            path = _status_path(name)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass
    return data


def _persist_all_runs() -> None:
    for run in list(registry.runs.values()):
        _persist_run_status(run)


async def _scheduled_pipeline_loop() -> None:
    """Start due scheduled pipelines without an external scheduler."""
    next_runs: dict[str, float] = {}
    while True:
        now = time.time()
        for definition in _list_definitions():
            schedule = definition.schedule
            if schedule is None or not schedule.enabled:
                next_runs.pop(definition.name, None)
                continue
            if definition.name not in next_runs:
                due = croniter(schedule.cron, now).get_next(float)
                next_runs[definition.name] = due
            due = next_runs[definition.name]
            if now < due:
                continue
            next_runs[definition.name] = croniter(schedule.cron, now).get_next(float)

            current = registry.runs.get(definition.name)
            if current is not None and current.status in (
                PipelineStatus.RUNNING,
                PipelineStatus.TIMEDOUT,
            ):
                continue
            if current is None:
                persisted = _read_persisted_status(definition.name)
                if persisted is not None and persisted.get("status") in (
                    PipelineStatus.RUNNING.value,
                    PipelineStatus.TIMEDOUT.value,
                ):
                    continue
            attempts = _schedule_attempts(definition.name) + 1
            _set_schedule_attempts(definition.name, attempts)
            if attempts >= 3:
                # Count this attempt before disabling, regardless of its
                # eventual outcome.
                schedule.enabled = False
                _save_definition_atomic(definition)
            if current is not None:
                runner.clear_run(current)

            registry.definitions[definition.name] = definition
            run = runner.build_run(definition)
            registry.runs[definition.name] = run
            runner.start_run(run)
            runner.notify_state_change()
        await asyncio.sleep(1)


# -- state serialization ---------------------------------------------------


def _serialize_pipeline_summary(defn: PipelineDef) -> dict:
    run = registry.runs.get(defn.name)
    persisted = _read_persisted_status(defn.name) if run is None else None
    status = (
        run.status.value
        if run is not None
        else (persisted.get("status", "IDLE") if persisted else "IDLE")
    )
    is_active = status in (PipelineStatus.RUNNING.value, PipelineStatus.TIMEDOUT.value)

    stages_out: list[dict] = []
    has_wait = False
    completed_stages = 0

    if run is not None:
        for stage in run.stages:
            stage_status = stage.status.value
            if stage.status == JobStatus.SUCCESS:
                completed_stages += 1
            jobs_out = []
            for job in stage.jobs:
                if job.status == JobStatus.WAIT:
                    has_wait = True
                jobs_out.append(
                    {
                        "name": job.name,
                        "status": job.status.value,
                        "exit_code": job.exit_code,
                        "work_dir": str(job.work_dir),
                        "has_log": job.log_path.is_file(),
                        "has_result": context.result_path(job).is_file(),
                        "reused": job.reused,
                        "warnings": list(job.warnings),
                        "error": job.error,
                    }
                )
            stages_out.append(
                {
                    "name": stage.name,
                    "status": stage_status,
                    "jobs": jobs_out,
                }
            )
    else:
        persisted_stages = {
            s["name"]: s for s in (persisted.get("stages") or [])
        } if persisted else {}
        for stage_name in defn.stages:
            p_stage = persisted_stages.get(stage_name)
            p_jobs = {
                j["name"]: j["status"] for j in (p_stage.get("jobs") or [])
            } if p_stage else {}
            p_reused = {
                j["name"]: bool(j.get("reused")) for j in (p_stage.get("jobs") or [])
            } if p_stage else {}
            stage_status = (
                p_stage.get("status", JobStatus.PENDING.value)
                if p_stage
                else JobStatus.PENDING.value
            )
            if stage_status == JobStatus.SUCCESS.value:
                completed_stages += 1
            jobs_out = []
            for job in defn.jobs:
                if job.stage != stage_name:
                    continue
                work_dir = config.PIPELINE_ROOT / defn.name / stage_name / job.name
                log_path = (
                    config.CONTROL_ROOT / defn.name / stage_name / job.name / "console.log"
                )
                j_status = p_jobs.get(job.name, JobStatus.PENDING.value)
                if j_status == JobStatus.WAIT.value:
                    has_wait = True
                jobs_out.append(
                    {
                        "name": job.name,
                        "status": j_status,
                        "exit_code": None,
                        "work_dir": str(work_dir),
                        "has_log": log_path.is_file(),
                        "has_result": (work_dir / context.RESULT_NAME).is_file(),
                        "reused": p_reused.get(job.name, False),
                        "warnings": [],
                        "error": None,
                    }
                )
            stages_out.append(
                {
                    "name": stage_name,
                    "status": stage_status,
                    "jobs": jobs_out,
                }
            )

    return {
        "name": defn.name,
        "status": status,
        "is_active": is_active,
        "is_scheduled": bool(defn.schedule and defn.schedule.enabled),
        "schedule": (
            defn.schedule.dict(exclude_none=True)
            if defn.schedule is not None else None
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


def _build_snapshot(
    q: str = "",
    status: str = "",
    sort: str = "name",
    order: str = "asc",
) -> dict:
    all_summaries = [_serialize_pipeline_summary(d) for d in _list_definitions()]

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


# -- SSE event hub ---------------------------------------------------------


class _EventHub:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def notify(self) -> None:
        for q in list(self._subscribers):
            if not q.full():
                try:
                    q.put_nowait(True)
                except asyncio.QueueFull:
                    pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)


# -- FastAPI app factory ---------------------------------------------------


def create_app() -> FastAPI:
    hub = _EventHub()
    shells = ShellManager()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        def _on_state_change() -> None:
            _persist_all_runs()
            hub.notify()

        runner.add_state_listener(_on_state_change)
        wait_task = asyncio.create_task(runner.wait_detection_loop(interval=0.5))
        schedule_task = asyncio.create_task(_scheduled_pipeline_loop())
        try:
            yield
        finally:
            wait_task.cancel()
            schedule_task.cancel()
            try:
                await wait_task
            except asyncio.CancelledError:
                pass
            try:
                await schedule_task
            except asyncio.CancelledError:
                pass
            runner.remove_state_listener(_on_state_change)
            shells.close_all()

    app = FastAPI(title="Sandfab Dashboard", lifespan=lifespan)
    app.state.shells = shells

    @app.middleware("http")
    async def _static_revalidate(request: Request, call_next):
        # Static JS/CSS must revalidate (etag) so a rebuilt image reaches
        # already-open tabs on reload instead of stale cached assets.
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # -- #1: List pipelines + KPIs -----------------------------------------

    @app.get("/api/pipelines")
    async def list_pipelines(
        q: str = Query(default=""),
        status: str = Query(default=""),
        sort: str = Query(default="name"),
        order: str = Query(default="asc"),
    ):
        return _build_snapshot(q=q, status=status, sort=sort, order=order)

    # -- #2: Create pipeline -----------------------------------------------

    @app.post("/api/pipelines", status_code=201)
    async def create_pipeline(payload: PipelinePayload):
        defn = _validate_payload(payload)
        path = _def_path(defn.name)
        if path.exists():
            raise HTTPException(
                status_code=409,
                detail=f"pipeline '{defn.name}' already exists",
            )
        _save_definition_atomic(defn)
        return _serialize_pipeline_summary(defn)

    # -- #3: Get pipeline definition for Edit page -------------------------

    @app.get("/api/pipelines/{name}")
    async def get_pipeline(name: str):
        defn = _load_definition(name)
        summary = _serialize_pipeline_summary(defn)
        return {
            "name": defn.name,
            "stages": list(defn.stages),
            "jobs": [
                {
                    "name": j.name,
                    "stage": j.stage,
                    "script": list(j.script),
                    "inputs": None if j.inputs is None else list(j.inputs),
                }
                for j in defn.jobs
            ],
            "secrets": list(defn.secrets),
            "timeout": defn.timeout,
            "schedule": (
                defn.schedule.dict(exclude_none=True)
                if defn.schedule is not None else None
            ),
            "status": summary["status"],
            "is_active": summary["is_active"],
            "has_wait": summary["has_wait"],
        }

    # -- pipeline.yml modal: generate canonical YAML / validate YAML text --
    # Neither operation persists anything; Apply + existing Save stay separate.

    @app.post("/api/pipeline-yaml/generate")
    async def generate_pipeline_yaml(payload: PipelinePayload):
        # Dump shape only, no cross-field validation: Create-view editor
        # state (e.g. blank name) must still render as editable YAML (Q13);
        # submitted text is fully validated by the validate operation.
        defn = PipelineDef(
            name=payload.name,
            stages=payload.stages,
            jobs=payload.jobs,
            secrets=payload.secrets,
            timeout=payload.timeout,
            schedule=payload.schedule,
        )
        return {"yaml": yaml.safe_dump(_definition_to_data(defn), sort_keys=False)}

    @app.post("/api/pipeline-yaml/validate")
    async def validate_pipeline_yaml(body: YamlValidateRequest):
        try:
            defn = parse_pipeline_yaml_text(body.yaml)
        except PipelineDefError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _definition_to_json(defn)

    # -- #4: Save edited pipeline definition -------------------------------

    @app.put("/api/pipelines/{name}")
    async def update_pipeline(name: str, payload: PipelinePayload, request: Request):
        old_path = _def_path(name)
        _load_definition(name)  # Ensure target exists and name is safe.
        defn = _validate_payload(payload)
        if (
            defn.schedule is not None
            and defn.schedule.enabled
            and _schedule_attempts(name) >= 3
        ):
            if not _authorized_schedule_override(request):
                raise HTTPException(
                    status_code=403,
                    detail="schedule exhausted; authenticated owner override required",
                )
            _set_schedule_attempts(name, 0)
        if defn.name != name:
            run = registry.runs.get(name)
            if run is not None and run.status in (
                PipelineStatus.RUNNING,
                PipelineStatus.TIMEDOUT,
            ):
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot rename active pipeline '{name}' ({run.status.value})",
                )
            new_path = _def_path(defn.name)
            if new_path.exists():
                raise HTTPException(
                    status_code=409,
                    detail=f"pipeline '{defn.name}' already exists",
                )
            _save_definition_atomic(defn)
            if run is not None:
                runner.clear_run(run)
                registry.runs.pop(name, None)
            old_path.unlink(missing_ok=True)
            _status_path(name).unlink(missing_ok=True)
            _schedule_state_path(name).unlink(missing_ok=True)
            registry.definitions.pop(name, None)
            runner.notify_state_change()
        else:
            _save_definition_atomic(defn)
        return _serialize_pipeline_summary(defn)

    # -- #5: Duplicate pipeline --------------------------------------------

    @app.post("/api/pipelines/{name}/duplicate", status_code=201)
    async def duplicate_pipeline(name: str, body: DuplicateRequest | None = None):
        source = _load_definition(name)

        if body is not None and body.name is not None:
            new_name = body.name.strip()
            target = _def_path(new_name)
            if target.exists():
                raise HTTPException(
                    status_code=409,
                    detail=f"pipeline '{new_name}' already exists",
                )
        else:
            candidate_name = f"{name}-copy"
            if not _def_path(candidate_name).exists():
                new_name = candidate_name
            else:
                idx = 2
                while True:
                    candidate_name = f"{name}-copy-{idx}"
                    if not _def_path(candidate_name).exists():
                        new_name = candidate_name
                        break
                    idx += 1

        cloned = PipelineDef(
            name=new_name,
            stages=list(source.stages),
            jobs=[
                JobDef(
                    name=j.name,
                    stage=j.stage,
                    script=list(j.script),
                    inputs=None if j.inputs is None else list(j.inputs),
                )
                for j in source.jobs
            ],
            secrets=list(source.secrets),
        )
        validate_pipeline_def(cloned)
        _save_definition_atomic(cloned)
        return _serialize_pipeline_summary(cloned)

    # -- #6: Delete pipeline -----------------------------------------------

    @app.delete("/api/pipelines/{name}")
    async def delete_pipeline(name: str):
        path = _def_path(name)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"pipeline '{name}' not found")
        run = registry.runs.get(name)
        if run is not None and run.status in (
            PipelineStatus.RUNNING,
            PipelineStatus.TIMEDOUT,
        ):
            raise HTTPException(
                status_code=409,
                detail=f"cannot delete active pipeline '{name}' ({run.status.value})",
            )
        if run is not None:
            runner.clear_run(run)
            registry.runs.pop(name, None)
        path.unlink(missing_ok=True)
        _status_path(name).unlink(missing_ok=True)
        _schedule_state_path(name).unlink(missing_ok=True)
        registry.definitions.pop(name, None)
        runner.notify_state_change()
        return {"deleted": name}

    # -- #7: Run / Re-run pipeline -----------------------------------------

    @app.post("/api/pipelines/{name}/run")
    async def run_pipeline(name: str, body: RunRequest | None = None):
        defn = _load_definition(name)
        confirm = body.confirm if body is not None else False
        from_stage = body.from_stage if body is not None else None
        start_index = 0
        if from_stage is not None:
            if from_stage not in defn.stages:
                raise HTTPException(
                    status_code=422,
                    detail=f"stage '{from_stage}' is not in pipeline '{name}'",
                )
            start_index = defn.stages.index(from_stage)
            unusable = runner.unusable_prior_stages(
                name, defn.stages[:start_index], registry.runs.get(name)
            )
            if unusable:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"cannot resume at '{from_stage}': earlier stage(s) "
                        f"{', '.join(unusable)} did not succeed or have no "
                        "prior output"
                    ),
                )

        decision = registry.rerun_decision(name, confirm=confirm)

        if decision == "block":
            return JSONResponse(
                status_code=409,
                content={
                    "detail": f"pipeline '{name}' already has an active run",
                    "needs_confirm": False,
                },
            )
        if decision == "warn":
            return JSONResponse(
                status_code=409,
                content={
                    "detail": f"pipeline '{name}' has a finished run; confirm to clear and re-run",
                    "needs_confirm": True,
                },
            )
        if start_index > 0 and decision == "start" and not confirm:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": f"clear stages from '{from_stage}' onward and resume?",
                    "needs_confirm": True,
                },
            )
        if decision == "clear":
            prev = registry.runs.pop(name, None)
            if prev is not None:
                if start_index > 0:
                    runner.clear_run_from_stage(prev, start_index)
                else:
                    runner.clear_run(prev)
        elif start_index > 0:
            runner.clear_stage_trees(name, defn.stages[start_index:])

        # A successfully accepted manual run starts a fresh three-attempt
        # schedule budget; it does not implicitly re-enable an exhausted
        # schedule.
        _set_schedule_attempts(name, 0)
        registry.definitions[name] = defn
        run = runner.build_run(defn)
        if start_index > 0:
            runner.mark_prior_stages_complete(run, start_index)
        registry.runs[name] = run
        runner.start_run(run, start_index=start_index)
        runner.notify_state_change()
        return _serialize_pipeline_summary(defn)

    # -- #8: Resume TIMEDOUT run -------------------------------------------

    @app.post("/api/pipelines/{name}/resume")
    async def resume_pipeline(name: str):
        defn = _load_definition(name)
        try:
            runner.resume(name)
        except runner.ResumeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _serialize_pipeline_summary(defn)

    # -- #9: Cancel active run ---------------------------------------------

    @app.post("/api/pipelines/{name}/cancel")
    async def cancel_pipeline(name: str):
        defn = _load_definition(name)
        try:
            runner.cancel(name)
        except runner.CancelError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _serialize_pipeline_summary(defn)

    # -- Job result.md (redacted) ------------------------------------------

    @app.get("/api/pipelines/{name}/stages/{stage}/jobs/{job}/result")
    async def get_job_result(name: str, stage: str, job: str):
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            raise HTTPException(status_code=422, detail="invalid pipeline/stage/job name")
        path = config.PIPELINE_ROOT / name / stage / job / context.RESULT_NAME
        try:
            safe_path = config.assert_contained(path, path)
        except config.PathSafetyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        defn = registry.definitions.get(name)
        if defn is None:
            try:
                defn = _load_definition(name)
            except HTTPException:
                defn = None
        secrets = list(defn.secrets) if defn is not None else []
        content = context.read_result(safe_path, secrets)
        if content is None:
            raise HTTPException(status_code=404, detail="result not found")

        warnings: list[str] = []
        error = None
        reused = False
        run = registry.runs.get(name)
        if run is not None:
            for st in run.stages:
                for js in st.jobs:
                    if st.name == stage and js.name == job:
                        warnings, error, reused = list(js.warnings), js.error, js.reused
        return {
            "pipeline": name,
            "stage": stage,
            "job": job,
            "content": content,
            "warnings": warnings,
            "error": error,
            "reused": reused,
        }

    # -- #10: Fetch historical console.log ---------------------------------

    @app.get("/api/pipelines/{name}/stages/{stage}/jobs/{job}/logs")
    async def get_job_logs(
        name: str,
        stage: str,
        job: str,
        q: str = Query(default=""),
        raw: bool = Query(default=False),
    ):
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            raise HTTPException(status_code=422, detail="invalid pipeline/stage/job name")
        log_path = config.CONTROL_ROOT / name / stage / job / "console.log"
        try:
            safe_path = config.assert_contained(log_path, log_path)
        except config.PathSafetyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if not safe_path.is_file():
            raise HTTPException(status_code=404, detail="log not found")

        raw_text = safe_path.read_bytes().decode("utf-8", errors="replace")
        q_clean = q.strip().lower()
        if raw and not q_clean:
            lines = raw_text.splitlines()
            total_lines = len(lines)
            content = raw_text
            matched_lines = total_lines
        else:
            cleaned = context.clean_terminal(raw_text)
            lines = cleaned.splitlines()
            total_lines = len(lines)
            if q_clean:
                matched = [ln for ln in lines if q_clean in ln.lower()]
                content = "\n".join(matched)
                matched_lines = len(matched)
            else:
                content = cleaned
                matched_lines = total_lines

        return {
            "pipeline": name,
            "stage": stage,
            "job": job,
            "content": content,
            "total_lines": total_lines,
            "matched_lines": matched_lines,
        }

    # -- #11: WebSocket PTY terminal ---------------------------------------

    @app.websocket("/ws/pipelines/{name}/stages/{stage}/jobs/{job}/terminal")
    async def job_terminal_ws(websocket: WebSocket, name: str, stage: str, job: str):
        await websocket.accept()
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            await websocket.close(code=4400)
            return

        run = registry.runs.get(name)
        job_state = None
        if run is not None:
            for st in run.stages:
                if st.name == stage:
                    for jb in st.jobs:
                        if jb.name == job:
                            job_state = jb
                            break

        if job_state is None:
            # Fallback: replay on-disk log if present, then close.
            log_path = config.CONTROL_ROOT / name / stage / job / "console.log"
            try:
                safe_path = config.assert_contained(log_path, log_path)
                if safe_path.is_file():
                    await websocket.send_text(
                        safe_path.read_bytes().decode("utf-8", errors="replace")
                    )
                    await websocket.close(code=1000)
                    return
            except config.PathSafetyError:
                pass
            await websocket.close(code=4404)
            return

        # If job is still PENDING, wait until it starts (or is skipped/cleared).
        if job_state.status == JobStatus.PENDING and job_state.pty is None:
            await job_state.started.wait()

        pty_session = job_state.pty
        if pty_session is None:
            if job_state.log_path.is_file():
                await websocket.send_text(
                    job_state.log_path.read_bytes().decode("utf-8", errors="replace")
                )
            await websocket.close(code=1000)
            return

        # Subscribe first, then snapshot existing console.log so nothing is missed.
        sub = pty_session.subscribe()
        try:
            if job_state.log_path.is_file():
                replay = job_state.log_path.read_bytes()
                if replay:
                    await websocket.send_text(replay.decode("utf-8", errors="replace"))

            async def pump_output() -> None:
                while True:
                    if sub.overflowed:
                        await websocket.close(code=sub.close_code or 4408)
                        return
                    if pty_session.exit_code is not None and sub.queue.empty():
                        return
                    get_task = asyncio.create_task(sub.queue.get())
                    exit_task = asyncio.create_task(pty_session.wait())
                    done, pending = await asyncio.wait(
                        {get_task, exit_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if get_task in done:
                        chunk = get_task.result()
                        sub.bytes = max(0, sub.bytes - len(chunk))
                        await websocket.send_text(
                            chunk.decode("utf-8", errors="replace")
                        )
                    else:
                        # Process exited; drain remaining queued chunks.
                        while not sub.queue.empty():
                            chunk = sub.queue.get_nowait()
                            sub.bytes = max(0, sub.bytes - len(chunk))
                            await websocket.send_text(
                                chunk.decode("utf-8", errors="replace")
                            )
                        return

            async def pump_input() -> None:
                while True:
                    msg = await websocket.receive_text()
                    try:
                        parsed = json.loads(msg)
                    except ValueError:
                        pty_session.write(msg.encode("utf-8"))
                        continue
                    if isinstance(parsed, dict):
                        msg_type = parsed.get("type")
                        if msg_type == "input":
                            data = parsed.get("data", "")
                            if isinstance(data, str):
                                pty_session.write(data.encode("utf-8"))
                        elif msg_type == "resize":
                            rows = int(parsed.get("rows", 0))
                            cols = int(parsed.get("cols", 0))
                            pty_session.resize(rows, cols)

            out_task = asyncio.create_task(pump_output())
            in_task = asyncio.create_task(pump_input())
            done, pending = await asyncio.wait(
                {out_task, in_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            try:
                await websocket.close(code=1000)
            except Exception:
                pass
        except WebSocketDisconnect:
            pass
        finally:
            pty_session.unsubscribe(sub)

    # -- #12: SSE live status events ---------------------------------------

    @app.get("/api/events")
    async def sse_events(request: Request, once: bool = Query(default=False)):
        async def event_stream():
            q = hub.subscribe()
            try:
                payload = json.dumps(_build_snapshot())
                yield f"data: {payload}\n\n"
                if once:
                    return
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        await asyncio.wait_for(q.get(), timeout=15.0)
                        payload = json.dumps(_build_snapshot())
                        yield f"data: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                hub.unsubscribe(q)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # -- Interactive container terminals -----------------------------------

    @app.get("/api/terminals")
    async def list_terminals():
        return {"terminals": shells.list_sessions()}

    @app.post("/api/terminals", status_code=201)
    async def create_terminal(body: TerminalCreateRequest | None = None):
        name = body.name if body else None
        try:
            session = await shells.create(name=name)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return session.to_dict()

    @app.patch("/api/terminals/{session_id}")
    async def rename_terminal(session_id: str, body: TerminalRenameRequest):
        try:
            session = shells.rename(session_id, body.name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if session is None:
            raise HTTPException(status_code=404, detail="terminal session not found")
        return session.to_dict()

    @app.post("/api/terminals/{session_id}/restart")
    async def restart_terminal(session_id: str):
        session = await shells.restart(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="terminal session not found")
        return session.to_dict()

    @app.delete("/api/terminals/{session_id}")
    async def delete_terminal(session_id: str):
        if not shells.delete(session_id):
            raise HTTPException(status_code=404, detail="terminal session not found")
        return {"deleted": session_id}

    @app.websocket("/ws/terminals/{session_id}")
    async def interactive_terminal_ws(websocket: WebSocket, session_id: str):
        if not _is_same_origin(websocket):
            await websocket.close(code=4403)
            return
        await websocket.accept()

        session = shells.get(session_id)
        if session is None:
            await websocket.close(code=4404)
            return

        sub = session.subscribe()
        try:
            replay = session.get_scrollback()
            if replay:
                await websocket.send_text(replay.decode("utf-8", errors="replace"))

            if not session.is_alive:
                await websocket.close(code=1000)
                return

            async def pump_output() -> None:
                while True:
                    if sub.overflowed:
                        await websocket.close(code=sub.close_code or 4408)
                        return
                    if session.exit_code is not None and sub.queue.empty():
                        return
                    get_task = asyncio.create_task(sub.queue.get())
                    exit_task = asyncio.create_task(session.wait())
                    done, pending = await asyncio.wait(
                        {get_task, exit_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if get_task in done:
                        chunk = get_task.result()
                        sub.bytes = max(0, sub.bytes - len(chunk))
                        await websocket.send_text(
                            chunk.decode("utf-8", errors="replace")
                        )
                    else:
                        while not sub.queue.empty():
                            chunk = sub.queue.get_nowait()
                            sub.bytes = max(0, sub.bytes - len(chunk))
                            await websocket.send_text(
                                chunk.decode("utf-8", errors="replace")
                            )
                        return

            async def pump_input() -> None:
                while True:
                    msg = await websocket.receive_text()
                    try:
                        parsed = json.loads(msg)
                    except ValueError:
                        session.write(msg.encode("utf-8"))
                        continue
                    if isinstance(parsed, dict):
                        msg_type = parsed.get("type")
                        if msg_type == "input":
                            data = parsed.get("data", "")
                            if isinstance(data, str):
                                session.write(data.encode("utf-8"))
                        elif msg_type == "resize":
                            rows = int(parsed.get("rows", 0))
                            cols = int(parsed.get("cols", 0))
                            session.resize(rows, cols)
                        elif msg_type == "clear":
                            session.clear_scrollback()

            out_task = asyncio.create_task(pump_output())
            in_task = asyncio.create_task(pump_input())
            done, pending = await asyncio.wait(
                {out_task, in_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            try:
                await websocket.close(code=1000)
            except Exception:
                pass
        except WebSocketDisconnect:
            pass
        finally:
            session.unsubscribe(sub)

    # -- SPA routes --------------------------------------------------------

    def _serve_index():
        index_path = _STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="UI assets not found")
        return FileResponse(index_path, media_type="text/html")

    @app.get("/")
    @app.get("/pipelines")
    @app.get("/pipelines/new")
    @app.get("/pipelines/{name}/edit")
    @app.get("/terminals")
    @app.get("/analytics")
    async def spa_routes(name: str | None = None):
        return _serve_index()

    return app


app = create_app()


def main() -> None:
    import uvicorn

    # Use CPython's asyncio loop rather than uvloop: uvloop runs preexec_fn
    # before dup2-ing the PTY slave onto fd 0, breaking TIOCSCTTY in PtySession.
    uvicorn.run(
        "sandfab.web:app",
        host="0.0.0.0",
        port=config.PORT,
        loop="asyncio",
        log_level="info",
    )


if __name__ == "__main__":
    main()
