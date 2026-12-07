"""Stage-to-stage context: compact handoffs plus cleaned, redacted audit logs.

For a stage N, `build_stage_context` snapshots all earlier jobs' output into the
control tree (`$CONTEXT` handoff, `$CONTEXT_RAW` aggregate, and
`$CONTEXT_DIR/<stage>/<job>.log`) and builds the tail-capped `$PREV` string for
the immediately preceding stage. The raw `console.log` is never modified; only
the passed copies are cleaned/redacted.
"""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from sandfab import config

PREV_MAX_BYTES = 64 * 1024
PREV_JOB_MAX_BYTES = 32 * 1024
HANDOFF_PREVIEW_MAX_BYTES = 512

_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[()][0-9A-Za-z]"  # charset selection
    r"|\x1b[@-Z\\-_=>]"  # other 2-char escapes
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b([A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key)[A-Za-z0-9_]*)"
        r"(\s*[=:]\s*)(\S+)"
    ),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
]


@dataclass
class StageContext:
    context_file: Path | None = None
    raw_context_file: Path | None = None
    context_dir: Path | None = None
    prev: str = ""


def clean_terminal(text: str) -> str:
    """Strip escapes, resolve carriage-return redraws, drop control chars."""
    text = _ANSI_RE.sub("", text).replace("\r\n", "\n")
    lines = [line.rsplit("\r", 1)[-1] for line in text.split("\n")]
    return _CTRL_RE.sub("", "\n".join(lines))


def remove_echo(text: str, typed: str) -> str:
    """Drop lines that are exactly something the user typed into the PTY."""
    typed_lines = {t.strip() for t in re.split(r"[\r\n]+", typed) if t.strip()}
    if not typed_lines:
        return text
    return "\n".join(ln for ln in text.split("\n") if ln.strip() not in typed_lines)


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


def job_context(job, values) -> str:
    """One job's cleaned + redacted contribution: `output:` file, else its log."""
    if job.output:
        out = _read(job.work_dir / job.output)
        if out and out.strip():
            return redact(out.replace("\r\n", "\n").strip(), values)
    raw = _read(job.log_path) or ""
    text = clean_terminal(raw)
    typed = _read(job.log_path.parent / "input.log") or ""
    return redact(remove_echo(text, typed), values).strip()


def _tail(text: str, limit: int) -> str:
    return text[-limit:] if len(text) > limit else text


def build_stage_context(run, stage_index: int) -> StageContext:
    """Snapshot context for stage_index; idempotent per run (cached)."""
    cached = run.context_cache.get(stage_index)
    if cached is not None:
        return cached
    if stage_index <= 0:
        ctx = StageContext()
        run.context_cache[stage_index] = ctx
        return ctx

    values = secret_values(run.secrets)
    stage = run.stages[stage_index]
    base = config.CONTROL_ROOT / run.pipeline_name / stage.name / "context"
    sections: list[str] = []
    prev_sections: list[str] = []
    for i in range(stage_index):
        for job in run.stages[i].jobs:
            text = job_context(job, values)
            job_file = base / job.stage / f"{job.name}.log"
            job_file.parent.mkdir(parents=True, exist_ok=True)
            job_file.write_text(text + "\n" if text else "", encoding="utf-8")
            sections.append(f"[{job.stage}/{job.name}]\n{text}")
            if i == stage_index - 1 and text:
                prev_sections.append(_tail(text, PREV_JOB_MAX_BYTES))

    all_file = base / "all.log"
    all_file.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    handoff = {
        "version": 1,
        "stage": stage.name,
        "prior_stages": [
            {
                "stage": run.stages[i].name,
                "jobs": [
                    {
                        "name": job.name,
                        "status": job.status.value,
                        "output": job.output,
                        "context_file": f"{job.stage}/{job.name}.log",
                        "preview": _tail(job_context(job, values), HANDOFF_PREVIEW_MAX_BYTES),
                    }
                    for job in run.stages[i].jobs
                ],
            }
            for i in range(stage_index)
        ],
        "raw_context_file": "all.log",
    }
    handoff_file = base / "handoff.json"
    handoff_file.write_text(
        json.dumps(handoff, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    ctx = StageContext(
        context_file=handoff_file,
        raw_context_file=all_file,
        context_dir=base,
        prev=_tail("\n".join(prev_sections).strip(), PREV_MAX_BYTES),
    )
    run.context_cache[stage_index] = ctx
    return ctx
