"""In-memory registries and the pure re-run decision.

The single place that mutates the definition and run registries. Enforces
global pipeline-name uniqueness and the one-run-per-name re-run policy.
"""

from sandfab.models import PipelineDef
from sandfab.states import PipelineStatus

# Registered definitions keyed by pipeline name.
definitions: dict[str, PipelineDef] = {}

# Live run state keyed by pipeline name. Typed loosely (RunState lives in
# runner.py) to avoid an import cycle.
runs: dict[str, object] = {}

# Number of scheduled attempts since the last manual run.  The web layer
# persists this alongside the definition because the scheduler is in-process.
scheduled_attempts: dict[str, int] = {}


def register_definition(definition: PipelineDef) -> None:
    if definition.name in definitions:
        raise ValueError(f"pipeline '{definition.name}' is already registered")
    definitions[definition.name] = definition


def rerun_decision(name: str, confirm: bool) -> str:
    """Return the re-run action for `name`.

    'block'  -> a run is in progress (RUNNING or TIMEDOUT), refuse.
    'warn'   -> finished run (SUCCESS or FAILED) and no confirmation yet.
    'clear'  -> finished run and confirmed; clear trees then start fresh.
    'start'  -> no existing run; start one.
    """
    run = runs.get(name)
    if run is None:
        return "start"

    status = run.status
    if status in (PipelineStatus.RUNNING, PipelineStatus.TIMEDOUT):
        return "block"
    if status in (
        PipelineStatus.SUCCESS,
        PipelineStatus.FAILED,
        PipelineStatus.CANCELLED,
    ):
        return "clear" if confirm else "warn"
    return "start"
