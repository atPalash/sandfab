"""Read and atomically replace pipeline YAML files."""

import os
from pathlib import Path

import yaml

from sandfab import config
from sandfab.models import (
    PipelineDef,
    PipelineDefError,
    is_safe_name,
    load_pipeline_yaml,
)


class MissingDefinition(LookupError):
    pass


def path_for(name: str) -> Path:
    if not is_safe_name(name):
        raise PipelineDefError(f"invalid pipeline name '{name}'")
    candidate = config.DEFINITIONS_ROOT / f"{name}.yml"
    try:
        return config.assert_contained(candidate, candidate)
    except config.PathSafetyError as exc:
        raise PipelineDefError(str(exc)) from exc


def load(name: str) -> PipelineDef:
    path = path_for(name)
    if not path.is_file():
        raise MissingDefinition(f"pipeline '{name}' not found")
    return load_pipeline_yaml(path)


def list_all() -> list[PipelineDef]:
    if not config.DEFINITIONS_ROOT.is_dir():
        return []
    result: list[PipelineDef] = []
    for path in sorted(config.DEFINITIONS_ROOT.glob("*.yml")):
        try:
            defn = load_pipeline_yaml(path)
        except (PipelineDefError, OSError, UnicodeDecodeError):
            continue
        result.append(defn)
    return result


def to_data(definition: PipelineDef) -> dict:
    data = definition.model_dump(exclude_none=True)
    if not definition.secrets:
        data.pop("secrets")
    return data


def save(definition: PipelineDef) -> Path:
    path = path_for(definition.name)
    config.DEFINITIONS_ROOT.mkdir(parents=True, exist_ok=True)
    data = to_data(definition)
    tmp = path.with_suffix(".yml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)
    return path
