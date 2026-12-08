# sandfab — v1 Intent

Finalized requirements for a from-scratch CI engine that looks and behaves like
GitLab CI. No real GitLab is involved. The whole system runs inside one
long-lived Podman container, and the pipeline view is rendered **in the
terminal** (no web UI / browser in this MVP — that is deferred to a later MVP).

## 1. Pipeline definition

- Source of truth is a `pipeline.yml`, GitLab-ish in shape:
  - an ordered `stages:` list, and
  - jobs that each name their `stage` and carry a `script:` (a list of shell
    commands).
- Pipeline, stage, and job all have **names**:
  - pipeline name is unique globally,
  - stage name is unique within its pipeline,
  - job name is unique within its stage.
- A stage has **1 to 5 jobs**.

## 2. Execution model

- Jobs within a stage run **in parallel**.
- Stages run **sequentially**; a stage starts only after the previous stage
  fully succeeds.
- Each job is `bash -e` over its `script:` lines, run **on its own PTY**. The
  first non-zero exit fails the job.
- A failed job fails its stage; all downstream stages are **SKIPPED**.
- No `allow_failure` concept in v1.

## 3. Trigger

- A **foreground CLI command**, run inside the container:
  `sandfab <pipeline> run` runs a pipeline. A name resolves to
  `/home/sandfab/work/definitions/<name>.yml` or a bundled example. It runs
  the pipeline, renders the live view, and exits with the run's status code.
  `sandfab list` lists user-installed pipelines from
  `/home/sandfab/work/definitions/`; bundled examples are not listed.
  Pipeline-specific lifecycle
  commands use `sandfab <pipeline> status`, which prints the pipeline, stage,
  and job tree with current statuses, plus `sandfab <pipeline> attach` and
  `sandfab <pipeline> cancel`. Use `sandfab <pipeline> duplicate <new-name>`
  to copy a validated definition without copying prior run data.
  Interactive runs are hosted in a tmux session.
  If a persisted run is `RUNNING` but its tmux session no longer exists
  (for example after a container restart), `status` changes it to `ORPHANED`;
  it must be started again rather than attached.

## 4. Container and filesystem

- **Podman only.** One long-lived container, started once and kept running.
- Engine, web UI, and all jobs run as processes **inside this single
  container**. Jobs are plain processes — no per-job sandbox. "Isolated" means
  the container is isolated from the host.
- Container user is **`sandfab`**, home `/home/sandfab`, with **passwordless
  `sudo`** so jobs can install packages at run time.
- The container **root filesystem is writable**. Package installs and other
  root writes persist for the life of the long-lived container and reset on the
  next rebuild. The **only persistent store** is the `sandfab-work` volume at
  `/home/sandfab/work` (also the engine's `HOME`); that is where all pipeline
  state and shared trees live.
- The **single security boundary is the host**: the container must not be able
  to write host files. This is enforced by **rootless Podman + `--userns=keep-id`**
  (in-container root, via `sudo`, maps only to the unprivileged host user) and
  by adding **no read-write host bind mounts**. It is *not* enforced by a
  read-only rootfs. There is no isolation between jobs or between pipelines
  inside the container.

## 5. Artifacts and stage-to-stage sharing

- Each job's directory is both its working directory and its output directory:

  ```
  /home/sandfab/work/pipeline/<pipeline>/<stage>/<job>
  ```

- A job's `cwd` is its own directory. The engine does **not** auto-copy job
  files between jobs; it does hand each job's `result.md` to the next stage as
  redacted inputs, with an `AGENTS.md` brief — see `handoff.md`.
- Jobs read earlier jobs' output **by path**, across the shared
  `…/pipeline/<pipeline>/` tree. The tree itself is the shared state that lets
  one stage pass information to the next.
- Old trees accumulate; v1 does **manual cleanup only**.

## 6. Concurrency and re-run

- Many **different** pipelines may run **concurrently**.
- The **same** pipeline cannot run twice at once — a re-run is **blocked**
  while a run of that name is in progress.
- Re-running a **finished** pipeline shows a **warning** ("this will clear the
  previous run of `<name>`"):
  - **`y`** accepts and deletes the existing
    `/home/sandfab/work/pipeline/<name>/` tree and starts a fresh run,
  - **`b`** backs up both the pipeline artifacts and control/log tree under
    `/home/sandfab/work/backups/<name>/<timestamp>/`, then starts a fresh run,
  - **`n`** or Enter cancels and leaves everything unchanged.
- One tree per pipeline name. No per-pipeline run history.

## 7. Timeout and resume

- Each pipeline run has a **60-minute wall-clock timeout** (default).
- On timeout the pipeline enters **TIMEDOUT**:
  - running job processes are **`SIGSTOP`**-ped and their PTYs kept alive,
  - the jobs are marked **TIMEDOUT**, and the command exits (code 124).
- **Resume** (`SIGCONT` the same processes) is **deferred to the next MVP**:
  the foreground command owns the run for its lifetime, so there is nothing to
  resume into once it exits. The engine still implements the freeze; re-exposing
  resume returns with the server/next MVP.

## 8. Terminal view and interactivity

- Every job is **PTY-backed**; output is always tee'd to its `console.log`.
- The default view is a **live dashboard** (see §9). You **attach** to a job to
  see its terminal:
  - the job's PTY is connected to your real terminal in raw passthrough —
    output streams out, your keystrokes go in, so interactive jobs can prompt;
  - attaching a **running** job shows its scrollback (replayed from
    `console.log`) then live output with a typeable cursor;
  - attaching a **finished** job replays its stored log;
  - **Ctrl-A then d** detaches back to the dashboard (screen-style, layout
    independent; `Ctrl-]` also detaches on US keyboards). Every other key,
    including `q`, is forwarded to the job; terminal **resize** (SIGWINCH) is
    forwarded while attached.
- Only one job is attached at a time (one real terminal); other parallel jobs
  keep running and logging meanwhile.
- A job blocked on input holds its stage until it is answered.
- **WAIT** detection ("blocked on stdin") is **best-effort**, via inspecting
  the job's process state on Linux (`/proc/<pid>`). It may occasionally
  mislabel RUNNING as WAIT or vice-versa.

## 9. Terminal pipeline view (GitLab-CI-like)

- Rendered in the terminal by the `sandfab <pipeline> run` command (no server, no browser).
- A **live dashboard**, redrawn in place: stages top to bottom, each job a row
  with a coloured **status glyph** (✓/✗/spinner/‖/»/○/hourglass), its status,
  and elapsed time; the overall pipeline status in the header.
- **Arrow keys** move the selection and **Enter** attaches the selected job's
  terminal (§8). There is no dashboard `q` command.
- The outer tmux session uses **Ctrl-A then d** to detach the whole running
  pipeline without stopping it. The detached worker continues until completion.
  When attached to a job, **Ctrl-A then d** returns to the dashboard first; the
  whole pipeline can then be detached from the dashboard.
- When stdin/stdout is not a TTY, the dashboard degrades to a plain line log of
  job state changes so the command stays script-usable.

## 10. States

- **Job:** PENDING, RUNNING, WAIT, SUCCESS, FAILED, SKIPPED, TIMEDOUT.
- **Pipeline:** RUNNING, SUCCESS, FAILED, TIMEDOUT.
- `WAIT` = running but blocked on terminal input (best-effort).
- `SKIPPED` = an upstream stage failed.
- `TIMEDOUT` = frozen by the pipeline timeout; resumable.

## 11. Stack

- **Python standard library** for the engine, PTY, and terminal UI (asyncio,
  `pty`, `termios`/`tty`, ANSI rendering), plus **PyYAML** and **pydantic** for
  the `pipeline.yml` model. No web framework, no third-party TUI library.

## 12. Definition of done (MVP demo)

Inside the container, run `sandfab demo run` → the terminal shows the live
dashboard with stages and jobs moving PENDING → RUNNING → (WAIT) →
SUCCESS/FAILED, a later stage consumes an earlier stage's output by path,
attaching a job (Enter) shows its live/replayed terminal and Ctrl-A then d
detaches,
and the command exits with the final pipeline status. A run exceeding 60
minutes goes **TIMEDOUT** and exits (resume deferred to the next MVP).

## 13. Module map

How the Python package (`sandfab/`) fits together:

    cli.py ──loads──> models.py ──registers──> registry.py
      │
      └──builds & drives──> runner.py ──spawns──> pty_session.py  (one per job)
                               │                        │
                               └──renders via──> tui.py <┘  (dashboard + attach)

    config.py (paths/limits/containment) and states.py (status enums)
    underpin all of the above.

- **`__init__.py`** — package marker; holds `__version__`.
- **`config.py`** — paths derived from `WORK_ROOT` (pipeline / control /
  definitions roots), the timeout and queue limits, and the `assert_contained()`
  path-safety check.
- **`states.py`** — the `JobStatus` and `PipelineStatus` enums.
- **`models.py`** — `PipelineDef` / `JobDef`, the duplicate-key-safe YAML loader,
  and all definition validation (raises `PipelineDefError` on any failure).
- **`registry.py`** — in-memory `definitions` / `runs` plus the `rerun_decision`.
- **`pty_session.py`** — one job's `bash -e` under a real PTY: output tee to
  `console.log`, subscriber fan-out, input/resize/signals, and `_job_env`
  (HOME, PATH, plus the handoff variables `RESULT`, `INPUTS_DIR`,
  `INPUT_FILE`, `SANDFAB_JOB_DIR`).
- **`context.py`** — stage handoff: job inputs, the `AGENTS.md` brief, and
  `result.md` finalization (see `handoff.md`).
- **`runner.py`** — asyncio orchestration: run state, stage sequencing, parallel
  jobs, skip propagation, timeout freeze/resume, stage handoff (`context.py`),
  and `--from-stage` (`start_run(start_index)` / `mark_prior_stages_complete`).
- **`tui.py`** — terminal dashboard and job attach (forwards keystrokes + resize,
  detach with Ctrl-A then d); `run_pipeline` dispatches to interactive or plain.
- **`cli.py`** — `sandfab <pipeline> run` / `list`, target resolution (definitions before
  bundled examples), the re-run clear, and the `--from-stage` flag.
