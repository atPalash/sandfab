"""Pipeline definition models, name/path safety, and the YAML loader.

`models.py` owns path-safety of names via `is_safe_name` and runs every
cross-field validation rule on `pipeline.yml` input. Any failure raises
`PipelineDefError` naming the offending element; nothing is registered.
"""

import re
from pathlib import PurePosixPath

import yaml
from croniter import croniter
from pydantic import BaseModel

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def is_safe_name(s) -> bool:
    return (
        isinstance(s, str)
        and 1 <= len(s) <= 100
        and _NAME_RE.match(s) is not None
        and s not in {".", ".."}
    )


class PipelineDefError(Exception):
    """Raised when a pipeline definition is invalid; the whole file is rejected."""


class DuplicateKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects any repeated mapping key."""

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise PipelineDefError(f"duplicate key '{key}' in pipeline definition")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


class JobDef(BaseModel):
    name: str
    stage: str
    script: list[str]
    output: str | None = None


class ScheduleDef(BaseModel):
    cron: str = "0 9 * * *"
    enabled: bool = False


class PipelineDef(BaseModel):
    name: str
    stages: list[str]
    jobs: list[JobDef]
    secrets: list[str] = []
    timeout: int | None = None
    schedule: ScheduleDef | None = None


def load_pipeline_yaml(path) -> PipelineDef:
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()

    try:
        data = yaml.load(text, Loader=DuplicateKeySafeLoader)
    except PipelineDefError:
        raise
    except yaml.YAMLError as exc:
        raise PipelineDefError(f"invalid YAML: {exc}") from exc

    if not isinstance(data, dict):
        raise PipelineDefError("pipeline definition must be a mapping")

    try:
        definition = PipelineDef(**data)
    except Exception as exc:
        raise PipelineDefError(f"invalid pipeline definition: {exc}") from exc

    _validate(definition)
    return definition


def validate_pipeline_def(definition: PipelineDef) -> PipelineDef:
    """Validate a PipelineDef instance against all cross-field rules."""
    _validate(definition)
    return definition


def _validate(definition: PipelineDef) -> None:
    # Pipeline name.
    if not is_safe_name(definition.name):
        raise PipelineDefError(f"invalid pipeline name '{definition.name}'")

    for secret in definition.secrets:
        if not _ENV_NAME_RE.match(secret):
            raise PipelineDefError(f"invalid secret name '{secret}'")

    if definition.timeout is not None and definition.timeout < 1:
        raise PipelineDefError("timeout must be at least 1 second")

    if definition.schedule is not None:
        schedule = definition.schedule
        if not schedule.cron.strip():
            raise PipelineDefError("schedule cron expression cannot be empty")
        try:
            croniter(schedule.cron)
        except (ValueError, KeyError) as exc:
            raise PipelineDefError(
                f"invalid schedule cron expression '{schedule.cron}'"
            ) from exc

    # Stages: non-empty, unique, each safe.
    if len(definition.stages) < 1:
        raise PipelineDefError("stages must contain at least one stage")
    seen_stages: set[str] = set()
    for stage in definition.stages:
        if not is_safe_name(stage):
            raise PipelineDefError(f"invalid stage name '{stage}'")
        if stage in seen_stages:
            raise PipelineDefError(f"duplicate stage '{stage}'")
        seen_stages.add(stage)

    # Jobs: non-empty.
    if len(definition.jobs) < 1:
        raise PipelineDefError("jobs must contain at least one job")

    seen_pairs: set[tuple[str, str]] = set()
    stage_counts: dict[str, int] = {stage: 0 for stage in definition.stages}
    for job in definition.jobs:
        if not is_safe_name(job.name):
            raise PipelineDefError(f"invalid job name '{job.name}'")
        if job.stage not in seen_stages:
            raise PipelineDefError(
                f"job '{job.name}' references unknown stage '{job.stage}'"
            )
        pair = (job.stage, job.name)
        if pair in seen_pairs:
            raise PipelineDefError(
                f"duplicate job '{job.name}' in stage '{job.stage}'"
            )
        seen_pairs.add(pair)

        if not isinstance(job.script, list) or len(job.script) < 1:
            raise PipelineDefError(
                f"job '{job.name}' script must be a non-empty list"
            )
        for line in job.script:
            if not isinstance(line, str) or line == "":
                raise PipelineDefError(
                    f"job '{job.name}' script lines must be non-empty strings"
                )

        if job.output is not None:
            out = PurePosixPath(job.output)
            if job.output == "" or out.is_absolute() or ".." in out.parts:
                raise PipelineDefError(
                    f"job '{job.name}' output must be a relative path "
                    "inside the job directory"
                )

        stage_counts[job.stage] += 1

    for stage, count in stage_counts.items():
        if not (1 <= count <= 5):
            raise PipelineDefError(
                f"stage '{stage}' has {count} jobs; must have between 1 and 5"
            )
