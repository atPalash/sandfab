"""Paths, limits, and the WORK_ROOT containment helper.

WORK_ROOT is the single writable mount. Every durable path is derived from it,
and `assert_contained` is the defense-in-depth check that a constructed path
resolves exactly to its intended location strictly under WORK_ROOT.
"""

import os
from pathlib import Path

WORK_ROOT = Path(os.environ.get("SANDFAB_WORK_ROOT", "/home/sandfab/work"))

PIPELINE_ROOT = WORK_ROOT / "pipeline"
CONTROL_ROOT = WORK_ROOT / ".sandfab"
RUNS_ROOT = CONTROL_ROOT / "runs"
DEFINITIONS_ROOT = WORK_ROOT / "definitions"

TIMEOUT_SECONDS = int(os.environ.get("SANDFAB_TIMEOUT", "3600"))
PORT = int(os.environ.get("SANDFAB_PORT", "8000"))

QUEUE_MAX_CHUNKS = 2000
QUEUE_MAX_BYTES = 16 * 1024 * 1024


class PathSafetyError(Exception):
    """Raised when a constructed path is not strictly contained in WORK_ROOT."""


def assert_contained(candidate: Path, expected: Path) -> Path:
    resolved = candidate.resolve()
    exp = expected.resolve()
    if resolved != exp:
        raise PathSafetyError(
            f"path {candidate} resolved to {resolved}, expected {exp}"
        )
    if resolved == WORK_ROOT or WORK_ROOT not in resolved.parents:
        raise PathSafetyError(f"path {resolved} is not strictly under {WORK_ROOT}")
    return resolved
