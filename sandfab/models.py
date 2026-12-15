"""Pipeline definition models, name/path safety, and the YAML loader.

`models.py` owns path-safety of names via `is_safe_name` and runs every
cross-field validation rule on `pipeline.yml` input. Any failure raises
`PipelineDefError` naming the offending element; nothing is registered.
"""

import re

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, field_validator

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
    # Unknown keys (including the removed `output:`) are rejected, not ignored.
    model_config = ConfigDict(extra="forbid")

    name: str
    stage: str
    script: list[str]
    # None = default (previous stage's results); [] = no inputs.
    inputs: list[str] | None = None

    @field_validator("script", mode="before")
    @classmethod
    def _script_string_to_list(cls, value):
        # `script: |` block or one-liner becomes a single element.
        return [value] if isinstance(value, str) else value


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
        return parse_pipeline_yaml_text(fh.read())


def parse_pipeline_yaml_text(text: str) -> PipelineDef:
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
            croniter(schedule.cron).get_next(float)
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
                f"job '{job.name}' script must not be empty"
            )
        for line in job.script:
            if not isinstance(line, str) or line == "":
                raise PipelineDefError(
                    f"job '{job.name}' script lines must be non-empty strings"
                )
        if not any(line.strip() for line in job.script):
            raise PipelineDefError(f"job '{job.name}' script is blank")

        stage_counts[job.stage] += 1

    stage_order = {stage: i for i, stage in enumerate(definition.stages)}
    for job in definition.jobs:
        _validate_inputs(job, stage_order, seen_pairs)

    for stage, count in stage_counts.items():
        if not (1 <= count <= 5):
            raise PipelineDefError(
                f"stage '{stage}' has {count} jobs; must have between 1 and 5"
            )


def _validate_inputs(job: JobDef, stage_order: dict[str, int], jobs: set) -> None:
    if job.inputs is None:
        return
    seen: set[str] = set()
    for ref in job.inputs:
        where = f"job '{job.stage}/{job.name}' input '{ref}'"
        parts = ref.split("/") if isinstance(ref, str) else []
        if len(parts) != 2:
            raise PipelineDefError(f"{where} must be written as stage/job")
        stage, name = parts
        if stage not in stage_order:
            raise PipelineDefError(f"{where} references unknown stage '{stage}'")
        if stage_order[stage] >= stage_order[job.stage]:
            raise PipelineDefError(f"{where} must come from an earlier stage")
        if (stage, name) not in jobs:
            raise PipelineDefError(f"{where} references unknown job")
        if ref in seen:
            raise PipelineDefError(f"{where} is listed twice")
        seen.add(ref)
