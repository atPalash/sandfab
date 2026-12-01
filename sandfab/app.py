"""FastAPI app: routes, the per-terminal WebSocket, templates, and static mount.

This is the only web layer. It wires the HTTP/JSON API and a WebSocket per open
job terminal onto the in-process engine (runner.py) and registries
(registry.py). On startup and on `GET /api/definitions/reload` it scans the
definitions directory under the single writable mount and registers every valid
pipeline, reporting (but not failing on) a bad file.
"""

import asyncio
import base64
import json
import logging
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.websockets import WebSocketDisconnect

from sandfab import config, registry, runner
from sandfab.models import load_pipeline_yaml
from sandfab.states import JobStatus, PipelineStatus

logger = logging.getLogger("sandfab.app")

_BASE_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _BASE_DIR / "templates"
_STATIC_DIR = _BASE_DIR / "static"

_MAX_INPUT_BYTES = 64 * 1024

app = FastAPI(title="sandfab")
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# -- definition discovery --------------------------------------------------


def scan_definitions() -> tuple[list[str], list[dict]]:
    """Scan DEFINITIONS_ROOT/*.yml (sorted) and (re)register every valid file.

    Clears the definition registry first so a reload is idempotent, then loads
    each file in filename order. A file that fails to parse/validate or whose
    name duplicates an earlier one is skipped and reported by filename, never
    fatal to the scan.
    """
    registry.definitions.clear()
    loaded: list[str] = []
    errors: list[dict] = []
    root = config.DEFINITIONS_ROOT
    if root.is_dir():
        for path in sorted(root.glob("*.yml"), key=lambda p: p.name):
            try:
                definition = load_pipeline_yaml(path)
                registry.register_definition(definition)
                loaded.append(definition.name)
            except Exception as exc:  # noqa: BLE001 - reported, not fatal
                logger.warning("definition %s rejected: %s", path.name, exc)
                errors.append({"file": path.name, "error": str(exc)})
    return loaded, errors


@app.on_event("startup")
async def _on_startup() -> None:
    scan_definitions()
    app.state.wait_detection_task = asyncio.ensure_future(
        runner.wait_detection_loop()
    )


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    task = getattr(app.state, "wait_detection_task", None)
    if task is not None:
        task.cancel()


# -- status payloads -------------------------------------------------------


def _pipeline_payload(name: str) -> dict:
    """Run/graph status for one pipeline, usable before or after a run."""
    definition = registry.definitions[name]
    run = registry.runs.get(name)
    run_stage_index = {}
    if run is not None:
        run_stage_index = {stage.name: stage for stage in run.stages}

    stages = []
    for stage_name in definition.stages:
        run_stage = run_stage_index.get(stage_name)
        job_status = {}
        if run_stage is not None:
            job_status = {job.name: job.status.value for job in run_stage.jobs}
        jobs = [
            {
                "name": job.name,
                "stage": stage_name,
                "status": job_status.get(job.name, JobStatus.PENDING.value),
            }
            for job in definition.jobs
            if job.stage == stage_name
        ]
        stages.append(
            {
                "name": stage_name,
                "status": run_stage.status.value
                if run_stage is not None
                else JobStatus.PENDING.value,
                "jobs": jobs,
            }
        )

    return {
        "name": name,
        "status": run.status.value if run is not None else "not run",
        "stages": stages,
    }


# -- JSON API --------------------------------------------------------------


@app.get("/api/pipelines")
async def api_pipelines() -> JSONResponse:
    items = []
    for name in sorted(registry.definitions):
        run = registry.runs.get(name)
        items.append(
            {
                "name": name,
                "status": run.status.value if run is not None else "not run",
            }
        )
    return JSONResponse({"pipelines": items})


@app.get("/api/pipelines/{name}")
async def api_pipeline(name: str) -> JSONResponse:
    if name not in registry.definitions:
        return JSONResponse(
            {"error": f"unknown pipeline '{name}'"}, status_code=404
        )
    return JSONResponse(_pipeline_payload(name))


@app.post("/api/definitions/reload")
async def api_reload() -> JSONResponse:
    loaded, errors = scan_definitions()
    return JSONResponse({"loaded": loaded, "errors": errors})


@app.post("/api/pipelines/{name}/run")
async def api_run(name: str, confirm: bool = False) -> JSONResponse:
    definition = registry.definitions.get(name)
    if definition is None:
        return JSONResponse(
            {"error": f"unknown pipeline '{name}'"}, status_code=404
        )

    decision = registry.rerun_decision(name, confirm)
    if decision == "block":
        return JSONResponse(
            {"error": f"pipeline '{name}' is already running"}, status_code=409
        )
    if decision == "warn":
        return JSONResponse(
            {
                "warning": f"this will clear the previous run of '{name}'",
                "name": name,
            },
            status_code=409,
        )

    if decision == "clear":
        try:
            runner.clear_run(registry.runs[name])
        except config.PathSafetyError as exc:
            logger.error("re-run clear refused for %s: %s", name, exc)
            return JSONResponse({"error": str(exc)}, status_code=500)
        except OSError as exc:
            logger.error("re-run clear failed for %s: %s", name, exc)
            return JSONResponse({"error": str(exc)}, status_code=500)

    run = runner.build_run(definition)
    registry.runs[name] = run
    runner.start_run(run)
    return JSONResponse({"name": name, "status": run.status.value})


@app.post("/api/pipelines/{name}/resume")
async def api_resume(name: str) -> JSONResponse:
    try:
        run = runner.resume(name)
    except runner.ResumeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse({"name": name, "status": run.status.value})


# -- page routes -----------------------------------------------------------


@app.get("/")
async def index(request: Request):
    pipelines = []
    for name in sorted(registry.definitions):
        run = registry.runs.get(name)
        pipelines.append(
            {
                "name": name,
                "status": run.status.value if run is not None else "not run",
            }
        )
    return templates.TemplateResponse(
        "index.html", {"request": request, "pipelines": pipelines}
    )


@app.get("/pipelines/{name}")
async def pipeline_page(request: Request, name: str):
    if name not in registry.definitions:
        return JSONResponse(
            {"error": f"unknown pipeline '{name}'"}, status_code=404
        )
    return templates.TemplateResponse(
        "pipeline.html",
        {"request": request, "pipeline": _pipeline_payload(name)},
    )


# -- WebSocket terminal ----------------------------------------------------


def _resolve_job(pipeline: str, stage: str, job: str):
    run = registry.runs.get(pipeline)
    if run is None:
        return None
    for stage_state in run.stages:
        if stage_state.name != stage:
            continue
        for job_state in stage_state.jobs:
            if job_state.name == job:
                return job_state
    return None


@app.websocket("/ws/jobs/{pipeline}/{stage}/{job}")
async def ws_job(websocket: WebSocket, pipeline: str, stage: str, job: str) -> None:
    await websocket.accept()
    job_state = _resolve_job(pipeline, stage, job)

    if job_state is None:
        await websocket.send_json(
            {
                "type": "error",
                "code": "no_job",
                "message": f"no live job for {pipeline}/{stage}/{job}",
            }
        )
        await websocket.close(code=4404)
        return

    if job_state.pty is None:
        if job_state.status == JobStatus.SKIPPED:
            await websocket.send_json(
                {
                    "type": "info",
                    "code": "no_output",
                    "message": "job was skipped and produced no output",
                }
            )
            await websocket.close(code=4405)
            return
        if job_state.status == JobStatus.PENDING:
            await websocket.send_json(
                {
                    "type": "info",
                    "code": "pending",
                    "message": "job has not started",
                }
            )
            await job_state.started.wait()
            # Re-check: the job either started (pty set, RUNNING) or was torn
            # down (skipped / run cleared).
            if job_state.status == JobStatus.SKIPPED:
                await websocket.close(code=4405)
                return
            if job_state.pty is None:
                await websocket.close(code=4404)
                return
            # fall through to the live path with a fresh atomic capture
        else:
            await websocket.close(code=4404)
            return

    await _serve_live(websocket, job_state)


async def _serve_live(websocket: WebSocket, job_state) -> None:
    """Replay console.log[0:N] then stream live, per the job's status.

    The capture of N and the subscriber registration happen in one synchronous
    stretch (no await between), so no byte is both replayed and streamed and
    none is dropped: the single-threaded read loop cannot interleave here.
    """
    pty = job_state.pty
    status = job_state.status
    register = status in (JobStatus.RUNNING, JobStatus.WAIT, JobStatus.TIMEDOUT)
    accept_input = status in (JobStatus.RUNNING, JobStatus.WAIT)

    # --- atomic capture: no await between the stat and subscribe() ---
    try:
        n = job_state.log_path.stat().st_size
    except OSError:
        n = 0
    sub = pty.subscribe() if register else None
    # --- end atomic capture ---

    replay = b""
    try:
        with open(job_state.log_path, "rb") as fh:
            replay = fh.read(n)
    except OSError:
        replay = b""
    if replay:
        await _send_data(websocket, replay)

    if sub is None:
        # Finished (SUCCESS/FAILED): read-only, ignore every inbound frame.
        await _drain_ignore(websocket)
        return

    try:
        close_code = await _pump(websocket, job_state, sub, accept_input)
    finally:
        pty.unsubscribe(sub)
    if close_code is not None:
        try:
            await websocket.close(code=close_code)
        except RuntimeError:
            pass


async def _send_data(websocket: WebSocket, chunk: bytes) -> None:
    await websocket.send_json(
        {"type": "data", "data": base64.b64encode(chunk).decode("ascii")}
    )


async def _drain_ignore(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return


class _Overflow(Exception):
    """Raised inside the output task when the subscriber is dropped (4408)."""


async def _pump(websocket: WebSocket, job_state, sub, accept_input: bool):
    """Stream live output and forward inbound frames until one side ends.

    Returns 4408 if the subscriber overflowed, else None.
    """
    out_task = asyncio.ensure_future(_output_task(websocket, sub))
    in_task = asyncio.ensure_future(_input_task(websocket, job_state, accept_input))
    done, pending = await asyncio.wait(
        {out_task, in_task}, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    for task in done:
        exc = task.exception()
        if isinstance(exc, _Overflow):
            return 4408
    return None


async def _output_task(websocket: WebSocket, sub) -> None:
    while True:
        getter = asyncio.ensure_future(sub.queue.get())
        closed = asyncio.ensure_future(sub.closed.wait())
        done, pending = await asyncio.wait(
            {getter, closed}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if sub.overflowed and closed in done:
            getter.cancel()
            raise _Overflow()
        if getter in done and not getter.cancelled():
            await _send_data(websocket, getter.result())


async def _input_task(websocket: WebSocket, job_state, accept_input: bool) -> None:
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            if text is None:
                continue
            try:
                frame = json.loads(text)
            except (ValueError, TypeError):
                continue
            if not isinstance(frame, dict):
                continue
            ftype = frame.get("type")
            if not accept_input:
                continue
            if ftype == "input":
                try:
                    data = base64.b64decode(frame.get("data", ""))
                except (ValueError, TypeError):
                    continue
                if len(data) > _MAX_INPUT_BYTES:
                    logger.debug("dropping oversized input frame")
                    continue
                job_state.pty.write(data)
            elif ftype == "resize":
                rows = frame.get("rows")
                cols = frame.get("cols")
                if isinstance(rows, int) and isinstance(cols, int):
                    job_state.pty.resize(rows, cols)
    except WebSocketDisconnect:
        return
