# sandfab — Stage handoff Intent

Status: implemented. Replaces the former `context.md` (`$CONTEXT`, `$PREV`,
`output:`). Open item: verify Kiro in the container (not logged in during
testing).

## Principle
Every job is a plain terminal job. Input and output are automatic; the user
writes only commands. Agent→subagent model: a job starts fresh, sees only its
inputs (brief), and returns one result (result.md).

## Job
```yaml
- name: risks
  stage: ai
  script: copilot -i "Discuss the 3 largest maintenance risks."
```
- `script:` only. Normalized once in the model loader to a list of strings:
  - a string/block (`|`) becomes one element (embedded newlines kept);
  - list elements may contain embedded newlines;
  - an empty or whitespace-only script is rejected at load.
  The runner joins elements with "\n" into script.sh (as today).
- Optional override only: `inputs: [stage/job, ...]` (replaces default), `inputs: []`.
  - Always `stage/job`; bare names rejected.
  - Stage must be earlier than the job's stage; the job must exist there.
  - YAML order preserved; duplicates rejected at load.

## Input (automatic)
- Default: results of all jobs in the previous stage (definition order).
  First stage: none.
- Before a job starts, the engine first DELETES the job's previous
  `result.md`, `inputs/` and `AGENTS.md` (stale-file protection), then writes:
  - `inputs/<stage>/<job>.md` — redacted copies of upstream result.md, whole
    files (no truncation);
  - `AGENTS.md` — brief: job `stage/job`, each input as `stage/job` + absolute
    path, and "When done, write your final answer to <abs path>/result.md".
    No inputs → "This job has no inputs.";
  - always created even with no inputs: `inputs/` (empty) and `$INPUT_FILE`
    (empty file).
- Missing upstream result.md (should not happen, see Rerun rules) → empty input
  file + a note in AGENTS.md "result of stage/job was not available".
- Env: `$RESULT` (abs path of result.md), `$INPUTS_DIR`, `$INPUT_FILE` (all inputs
  combined in input order, `## Input: stage/job` headers), `$SANDFAB_JOB_DIR`.
- stdin stays the terminal (needed for interactive jobs); inputs are files only.

## Brief delivery to AI clients — run them in the job directory
Only matters for AI clients; bash/python use the env vars above.
- AI clients are started in the job directory (the default cwd). There they
  load AGENTS.md through their own discovery, and can read `inputs/` and write
  `result.md` without extra permissions.
- Repositories and other directories are granted with `--add-dir <dir>`
  instead of `cd` (Claude: `claude -p --add-dir <dir> -- "<prompt>"`; the `--`
  stops `--add-dir` from taking the prompt as another directory). Plain shell
  steps may still `cd` (e.g. `cd repo && git diff > "$RESULT"`).
- Piping is always available: `claude -p "..." < "$INPUT_FILE"`.
- Verified in the container (Claude Code 2.1, Copilot CLI): both read the brief
  and inputs from the job dir, and a repo via `--add-dir`.
- Rejected: loading the brief from any cwd. A user-level Claude SessionStart
  hook is skipped under managed policy (`allowManagedHooksOnly`), and Copilot's
  `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` loads the brief but `-p` mode may not read
  the input files outside its cwd. No CLAUDE.md is written: this Claude build
  reads AGENTS.md natively.
- Kiro: reads AGENTS.md from its cwd (documented); not yet verified in the
  container (not logged in).

## Output (automatic) — every job ends with result.md
Finalization always runs after the job ends (success, failure, timeout kill,
cancel), in a `finally` path. First match wins:
1. Job/agent wrote `result.md` during this execution → keep as is (stale
   copies were deleted before start, so any file present is current).
2. Otherwise → cleaned terminal log (ANSI/redraws stripped, typed input
   removed). stdout and stderr share the terminal, so this is not stdout-only;
   write `> "$RESULT"` for pure stdout.
Warnings (shown on the job; status unchanged):
- full-screen program used and no result.md → "no result.md; used terminal log".
  Detected on the RAW log before cleaning (any alternate-screen enter escape);
- result is empty → "empty result".
Errors:
- result.md path is a directory, or the log/result can't be read/written →
  job marked FAILED with the reason in the job status/message; never silently
  an empty successful result.
- result.md in the work dir is never modified; redaction happens on copy into
  the next job's inputs/ and in the Result API.
- Failed jobs also get result.md (whatever was produced) for debugging.

## Statuses
- No new status. `--from-stage` reused jobs keep `SUCCESS` and get a `reused: true`
  flag (persisted run JSON, API, dashboard badge "reused").
- Stage/pipeline status logic unchanged (reused jobs count as SUCCESS).

## Files
- Work dir `pipeline/<p>/<stage>/<job>/`: AGENTS.md, inputs/, result.md
  + files the job creates.
- Control dir `.sandfab/<p>/<stage>/<job>/`: script.sh, console.log, input.log.
- Removed (no legacy support): `output:` job key; `$CONTEXT`, `$CONTEXT_DIR`,
  `$CONTEXT_RAW`, `$PREV`; _context/ copies, all.log, handoff.json.
  Pipelines using them must be updated (bundled examples are rewritten).

## Rerun / clearing
- Full rerun (confirmed), scheduled run (no confirmation), rename: clear the
  whole pipeline tree — both `pipeline/<p>/` and `.sandfab/<p>/` (script.sh,
  console.log, input.log, result.md, inputs/, AGENTS.md).
- `--from-stage X`: clear X onward in both trees; earlier results reused.
  NEW: refused unless every job in the earlier stages succeeded in the previous
  run (persisted status), not just "stage folder exists".
- Known gap today: a run with no in-memory previous run (e.g. after container
  restart, or scheduled) starts without clearing. Covered by the per-job
  delete-before-start rule above.
- Running/timed-out pipeline: rerun refused.
- No result history: only the latest run is kept.

## Dashboard
- Job panel gets a **Result** tab (Markdown view of result.md) next to the
  terminal log, plus the inputs the job received and its warnings.
- API: `GET /api/pipelines/{name}/stages/{stage}/jobs/{job}/result` returns the
  REDACTED result (same redaction as inputs). Raw file stays on disk.
  (The terminal log view is raw today; unchanged.)

## Other fixes
- Typed-echo removal: each typed line removes at most one matching output line.
- Old `context` job-name collision disappears with the new layout.
- Byte caps dropped: inputs are whole files, nothing goes into env vars.

## Implementation order
0. Stale-file fix on its own: delete the job's previous result/inputs/brief
   before spawn (also fixes current behaviour after restart/scheduled runs).
1. Spike: brief delivery (outcome: run AI clients in the job dir, repos via
   `--add-dir`; see Brief delivery).
2. models.py: `script:` normalization, `inputs:` parsing/validation (order,
   duplicates, earlier stage, existence).
3. context.py: input resolution, inputs/ copies with redaction, AGENTS.md
   generation, empty-input files, result finalization, raw-log full-screen
   detection, warnings/errors.
4. runner.py / pty_session.py: delete-before-start, prepare work dir, env vars
   finalize in `finally`, `reused` flag,
   stricter --from-stage check (also in cli.py and web.py).
5. (Dropped) hook installation — see Brief delivery.
6. web.py + static: Result tab, redacted result API, reused badge, warnings.
7. Examples rewritten (demo-ai plain commands; new demo with terminal, bash,
   python, claude -p, copilot -i, report; fix-repo grants the repo via --add-dir), README +
   intents.
8. Tests:
   - inputs: default, override, order, duplicate/bare/later-stage rejected,
     no-input job (empty inputs/, INPUT_FILE, AGENTS.md text);
   - stale result.md removed before start;
   - result precedence: agent-written, log fallback, full-screen warning,
     empty-result warning;
   - finalization after failure, kill/timeout, cancel; write error → FAILED;
   - redaction on copy and in the Result API;
   - reused flag; --from-stage refused after an earlier failed job;
   - script normalization (string, block, list, empty rejected);
   - job env vars.

## Known limits
- AGENTS.md is an instruction, not a guarantee; fallback is the terminal log.
- Brief delivery relies on each client discovering AGENTS.md in its cwd; an AI
  client started elsewhere (after `cd`) does not see the brief.
- Only the latest run is kept; a rerun (including scheduled runs) clears it.

## Later
- `format: json` + `when:` gating; needs/retry/allow_failure/manual approval;
  worktrees; export.
