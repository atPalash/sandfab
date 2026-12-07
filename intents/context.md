# sandfab — Stage context passing Intent

Requirement: stages receive the context of earlier stages **by default**. Users
must not hand-write relative paths such as
`$(<../../ask/copilot/answer.md)` to read earlier output. This supersedes the
"engine does not auto-copy anything between jobs" rule in `terminal.md` §5 for
terminal logs and declared outputs; jobs may still read artifacts by path.

## 1. Scope

- Every job in stage N receives the context of **all earlier stages**
  (cumulative, in stage order, jobs in definition order within a stage).
- The first stage has no context; its variables are empty.
- Always on. There is no opt-out in v1.

## 2. What counts as context

- By default, a job contributes its **terminal log** (`console.log`), cleaned
  and redacted (§4).
- A job may declare an optional `output:` in `pipeline.yml`, naming a file
  relative to its own job directory:

  ```yaml
  - name: copilot
    stage: ask
    output: answer.md
  ```

  When set, that file's contents (redacted) are the job's context
  **instead of** its terminal log. This is for jobs whose terminal log is not
  readable text, such as full-screen TUIs.
- `output:` is validated at load time: a safe relative path that stays inside
  the job's own directory (`assert_contained`). If the file is missing or
  empty when the job finishes successfully, the job's context falls back to
  its cleaned log.
- No other job files are included automatically.

## 3. Access inside a job

Context is snapshotted when the stage starts, so it is stable for the stage and
across a timeout resume.

- `$CONTEXT` — path to a compact `handoff.json` containing the stage name,
  prior job statuses, declared output names, per-job context file references,
  and a bounded redacted preview.
- `$CONTEXT_RAW` — path to the redacted `all.log` aggregate for deliberate
  debugging or compatibility with tools that require the full transcript.
- `$CONTEXT_DIR` — directory with one file per earlier job:
  `$CONTEXT_DIR/<stage>/<job>.log`.
- `$PREV` — existing variable, unchanged in shape: the previous stage's job
  contexts joined by newlines, without headers, tail-capped.
- Per-job context files and `$CONTEXT_RAW` are retained for audit/debugging.
  The handoff previews are capped at 512 bytes per job. `$PREV` is
  tail-capped (32 KB per job, 64 KB total) so it fits the
  argv/environment budget.
- Files live under the control tree
  (`/home/sandfab/work/.sandfab/<pipeline>/<stage>/context/`), not in the
  shared job output tree, so job directories stay clean.

## 4. Cleaning and redaction

Applied to the passed copies only. The raw `console.log` is never modified and
remains the replay source for attach (`terminal.md` §8).

- **Cleaning:** strip ANSI/OSC escape sequences, normalize CR/LF, trim.
- **Typed input:** input written to the job's PTY is recorded, and its echo is
  removed from the passed copy.
- **Secrets** are masked as `***`, using both:
  - **declared values** — a pipeline-level `secrets:` list of environment
    variable names; their values are resolved from the engine environment and
    masked by exact match. This is the reliable layer;
  - **pattern heuristics** — best-effort masking of `Bearer` tokens,
    `KEY=`/`TOKEN=`/`PASSWORD=` style assignments, common cloud/VCS token
    formats, and PEM blocks. Heuristics will miss some secrets; this is
    documented, not a guarantee.
- Redaction also applies to `output:` files and to `$PREV`.

## 5. Resume and `--from-stage`

- Starting a stage is idempotent: an existing snapshot is reused, not rebuilt.
- With `--from-stage`, stages that were skipped have no logs; they appear in
  the context as an empty entry rather than an error.

## 6. Residual risk

- The raw `console.log` on disk is **not** redacted, so secrets printed by a
  job remain in the control tree. Only the context passed to later stages is
  redacted.
- There is no isolation between jobs (`terminal.md` §4); a job can still read
  another job's raw log by path.

## 7. Handoff contract

The handoff is metadata first: stages should use `output` files and the
referenced per-job files when they need detail. They should not pass
`$CONTEXT_RAW` to every AI invocation. Raw aggregate context is opt-in for
debugging and legacy consumers only.

## 8. Demo (`examples/demo-ai.yml`)

The `review` and `report` jobs read `$CONTEXT` instead of
`../../ask/copilot/answer.md` and `../../prepare/question/prompt.txt`. The
`copilot` job declares `output: answer.md`.

## 9. Module impact

- `models.py` — `output:` on `JobDef`, `secrets:` on `PipelineDef`, validation.
- `context.py` (new) — clean, redact, snapshot context; `runner.py` calls it at
  stage start (cached per run) and replaces `_prev_stage_output`.
- `pty_session.py` — `_job_env` adds `CONTEXT` and `CONTEXT_DIR`; record PTY
  input for echo removal.
- `config.py` — context directory paths.
- `terminal.md` §5 — reword to point here.
