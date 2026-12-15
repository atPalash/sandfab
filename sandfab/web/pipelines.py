import hmac
import os

import yaml
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel

from sandfab import config
from sandfab.engine import handoff, runner
from sandfab.engine.pipelines import Pipelines
from sandfab.models import (
    PipelineDef,
    is_safe_name,
    parse_pipeline_yaml_text,
    validate_pipeline_def,
)
from sandfab.storage import definitions, workspace
from sandfab.web.snapshots import job_details, run_data, snapshot, summary


class RunRequest(BaseModel):
    confirm: bool = False
    from_stage: str | None = None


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


class YamlValidateRequest(BaseModel):
    yaml: str


def register(app: FastAPI, pipelines: Pipelines):
    @app.get("/api/pipelines")
    async def list_pipelines(
        q: str = Query(default=""),
        status: str = Query(default=""),
        sort: str = Query(default="name"),
        order: str = Query(default="asc"),
    ):
        return snapshot(pipelines, q=q, status=status, sort=sort, order=order)

    @app.post("/api/pipelines", status_code=201)
    async def create_pipeline(payload: PipelineDef):
        defn = validate_pipeline_def(payload)
        return summary(pipelines, pipelines.create(defn))

    @app.get("/api/pipelines/{name}")
    async def get_pipeline(name: str):
        definition = definitions.load(name)
        info = summary(pipelines, definition)
        return {
            **definition.model_dump(),
            **{k: info[k] for k in ("status", "is_active", "has_wait")},
        }

    # -- pipeline.yml modal: generate canonical YAML / validate YAML text --
    # Neither operation persists anything; Apply + existing Save stay separate.

    @app.post("/api/pipeline-yaml/generate")
    async def generate_pipeline_yaml(payload: PipelineDef):
        # Dump shape only, no cross-field validation: Create-view editor
        # state (e.g. blank name) must still render as editable YAML (Q13);
        # submitted text is fully validated by the validate operation.
        return {"yaml": yaml.safe_dump(definitions.to_data(payload), sort_keys=False)}

    @app.post("/api/pipeline-yaml/validate")
    async def validate_pipeline_yaml(body: YamlValidateRequest):
        return parse_pipeline_yaml_text(body.yaml).model_dump()

    @app.put("/api/pipelines/{name}")
    async def update_pipeline(name: str, payload: PipelineDef, request: Request):
        definition = pipelines.update(
            name, validate_pipeline_def(payload), _authorized_schedule_override(request)
        )
        return summary(pipelines, definition)

    @app.post("/api/pipelines/{name}/duplicate", status_code=201)
    async def duplicate_pipeline(name: str, body: DuplicateRequest | None = None):
        return summary(
            pipelines, pipelines.duplicate(name, body.name if body else None)
        )

    @app.delete("/api/pipelines/{name}")
    async def delete_pipeline(name: str):
        pipelines.delete(name)
        return {"deleted": name}

    @app.post("/api/pipelines/{name}/run")
    async def run_pipeline(name: str, body: RunRequest | None = None):
        definition = definitions.load(name)
        options = body or RunRequest()
        try:
            pipelines.start(
                definition, confirm=options.confirm, from_stage=options.from_stage
            )
        except OSError as exc:
            raise HTTPException(
                status_code=503,
                detail="Run could not start. Check workspace storage and permissions.",
            ) from exc
        return summary(pipelines, definition)

    @app.post("/api/pipelines/{name}/resume")
    async def resume_pipeline(name: str):
        defn = definitions.load(name)
        try:
            pipelines.resume(name)
        except runner.ResumeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return summary(pipelines, defn)

    @app.post("/api/pipelines/{name}/cancel")
    async def cancel_pipeline(name: str):
        defn = definitions.load(name)
        try:
            pipelines.cancel(name)
        except runner.CancelError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return summary(pipelines, defn)

    # -- Job result.md (redacted) ------------------------------------------

    @app.get("/api/pipelines/{name}/stages/{stage}/jobs/{job}/result")
    async def get_job_result(name: str, stage: str, job: str):
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            raise HTTPException(
                status_code=422, detail="invalid pipeline/stage/job name"
            )
        path = workspace.job_dir(name, stage, job) / handoff.RESULT_NAME
        try:
            safe_path = config.assert_contained(path, path)
        except config.PathSafetyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        run = pipelines.live.get(name)
        secrets = run.secrets if run else definitions.load(name).secrets
        content = handoff.read_result(safe_path, secrets)
        if content is None:
            raise HTTPException(status_code=404, detail="result not found")

        details = job_details(run_data(pipelines, name), stage, job)
        return {
            "pipeline": name,
            "stage": stage,
            "job": job,
            "content": content,
            "warnings": details.get("warnings", []),
            "error": details.get("error"),
            "reused": details.get("reused", False),
        }

    @app.get("/api/pipelines/{name}/stages/{stage}/jobs/{job}/logs")
    async def get_job_logs(
        name: str,
        stage: str,
        job: str,
        q: str = Query(default=""),
        raw: bool = Query(default=False),
    ):
        if not (is_safe_name(name) and is_safe_name(stage) and is_safe_name(job)):
            raise HTTPException(
                status_code=422, detail="invalid pipeline/stage/job name"
            )
        log_path = workspace.log_path(name, stage, job)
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
            cleaned = handoff.clean_terminal(raw_text)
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
