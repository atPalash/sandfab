"""Stage handoff: per-job inputs, the agent brief, and the job's result.md.

Before a job starts, `prepare_job` writes redacted
copies of its inputs (default: the previous stage's results) plus an AGENTS.md
brief into its work dir. After it ends, `finalize_result` guarantees a
result.md: the one the job/agent wrote, else the cleaned terminal log. The raw
`console.log` and upstream result.md files are never modified.
"""

import os
import re
import shutil
from collections import Counter
from pathlib import Path

RESULT_NAME = "result.md"
BRIEF_NAME = "AGENTS.md"
INPUTS_DIR_NAME = "inputs"
INPUT_FILE_NAME = "input.md"
WARN_NO_RESULT = "no result.md; used terminal log"
WARN_EMPTY = "empty result"

# Entering the alternate screen buffer marks a full-screen (TUI) program.
_ALT_SCREEN_RE = re.compile(rb"\x1b\[\?(?:1049|1047|47)h")

_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[()][0-9A-Za-z]"  # charset selection
    r"|\x1b[@-Z\\-_=>]"  # other 2-char escapes
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_SECRET_PATTERNS = [
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b([A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)[A-Za-z0-9_]*)"
        r"(\s*[=:]\s*)(\S+)"
    ),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
]


def clean_terminal(text: str) -> str:
    """Strip escapes, resolve carriage-return redraws, drop control chars."""
    text = _ANSI_RE.sub("", text).replace("\r\n", "\n")
    lines = [line.rsplit("\r", 1)[-1] for line in text.split("\n")]
    return _CTRL_RE.sub("", "\n".join(lines))


def remove_echo(text: str, typed: str) -> str:
    """Drop the terminal's echo of typed input: each typed line removes at most
    one matching output line, so program output that repeats it survives."""
    remaining = Counter(t.strip() for t in re.split(r"[\r\n]+", typed) if t.strip())
    if not remaining:
        return text
    kept = []
    for line in text.split("\n"):
        key = line.strip()
        if key and remaining[key] > 0:
            remaining[key] -= 1
            continue
        kept.append(line)
    return "\n".join(kept)


def secret_values(names) -> list[str]:
    values = [os.environ.get(n, "") for n in names]
    # Short values would mask innocent text; longest first avoids partial leaks.
    return sorted({v for v in values if len(v) >= 4}, key=len, reverse=True)


def redact(text: str, values) -> str:
    for value in values:
        text = text.replace(value, "***")

    def assign(m: re.Match) -> str:
        return f"{m.group(1)}{m.group(2)}***"

    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 3:
            text = pattern.sub(assign, text)
        elif pattern.groups == 1:
            text = pattern.sub(lambda m: f"{m.group(1)} ***", text)
        else:
            text = pattern.sub("***", text)
    return text


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return None


class ResultError(Exception):
    """A job's result.md could not be produced."""


def job_key(job) -> str:
    return f"{job.stage}/{job.name}"


def result_path(job) -> Path:
    return job.work_dir / RESULT_NAME


def input_file_path(job) -> Path:
    return job.log_path.parent / INPUT_FILE_NAME


def job_inputs(run, job) -> list:
    """The jobs whose results feed `job`, in input order."""
    if job.inputs is not None:
        by_key = {job_key(j): j for stage in run.stages for j in stage.jobs}
        return [by_key[key] for key in job.inputs]
    index = next(i for i, stage in enumerate(run.stages) if stage.name == job.stage)
    return list(run.stages[index - 1].jobs) if index > 0 else []


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def prepare_job(run, job) -> dict[str, str]:
    """Write the job's inputs and brief; return its handoff environment.

    Previous result.md, inputs/, AGENTS.md and the combined input file are
    deleted first, so nothing from an earlier execution is mistaken for
    current output. Other files in the work dir are left alone.
    """
    work_dir = job.work_dir
    control_dir = job.log_path.parent
    work_dir.mkdir(parents=True, exist_ok=True)
    control_dir.mkdir(parents=True, exist_ok=True)
    inputs_dir = work_dir / INPUTS_DIR_NAME
    input_file = input_file_path(job)
    for stale in (result_path(job), work_dir / BRIEF_NAME, inputs_dir, input_file):
        _remove(stale)
    inputs_dir.mkdir()

    values = secret_values(run.secrets)
    sections: list[str] = []
    listed: list[str] = []
    for source in job_inputs(run, job):
        key = job_key(source)
        raw = _read(result_path(source))
        text = redact(raw, values) if raw is not None else ""
        dest = inputs_dir / source.stage / f"{source.name}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        sections.append(f"## Input: {key}\n\n{text.rstrip()}\n")
        note = "" if raw is not None else f" (result of {key} was not available)"
        listed.append(f"- {key}: {dest}{note}")
    input_file.write_text("\n".join(sections), encoding="utf-8")

    result = result_path(job)
    if listed:
        inputs_text = "Results of earlier jobs (read these first):\n" + "\n".join(
            listed
        )
    else:
        inputs_text = "This job has no inputs."
    (work_dir / BRIEF_NAME).write_text(
        f"# Sandfab job: {job_key(job)}\n\n"
        "You are running as one job of a Sandfab pipeline.\n\n"
        f"## Inputs\n\n{inputs_text}\n\n"
        "## Result\n\n"
        f"When done, write your final answer to {result}.\n"
        "Only that file is passed to the next stage.\n",
        encoding="utf-8",
    )

    return {
        "RESULT": str(result),
        "INPUTS_DIR": str(inputs_dir),
        "INPUT_FILE": str(input_file),
        "SANDFAB_JOB_DIR": str(work_dir),
    }


def finalize_result(job) -> None:
    """Guarantee result.md: keep the job-written one, else the cleaned log.

    Sets `job.warnings`. Raises ResultError when no result can be produced.
    """
    job.warnings = []
    result = result_path(job)
    if result.is_dir():
        raise ResultError(f"result path {result} is a directory")
    try:
        raw = job.log_path.read_bytes() if job.log_path.exists() else b""
        if result.exists():
            text = result.read_bytes().decode("utf-8", "replace")
        else:
            typed = _read(job.log_path.parent / "input.log") or ""
            text = remove_echo(clean_terminal(raw.decode("utf-8", "replace")), typed)
            text = text.strip()
            text = text + "\n" if text else ""
            result.parent.mkdir(parents=True, exist_ok=True)
            result.write_text(text, encoding="utf-8")
            if _ALT_SCREEN_RE.search(raw):
                job.warnings.append(WARN_NO_RESULT)
    except OSError as exc:
        raise ResultError(f"cannot produce result for {job_key(job)}: {exc}") from exc
    if not text.strip():
        job.warnings.append(WARN_EMPTY)


def read_result(path: Path, secret_names) -> str | None:
    """A result's text with secrets masked, or None if it does not exist."""
    text = _read(path) if path.is_file() else None
    return None if text is None else redact(text, secret_values(secret_names))
