# sandfab v1 — Technical Design (revision 4)

## Overview

sandfab is a single-process Python application that runs inside one long-lived Podman
container and behaves like GitLab CI. One FastAPI/Uvicorn process serves the
server-rendered web UI, exposes a small JSON API, hosts a WebSocket endpoint per open
job terminal, and runs the pipeline execution engine on the same asyncio event loop.
There is no database and no external service: pipeline definitions are read from
`pipeline.yml` files, and all mutable runtime state (which runs are active, each job's
status, PTY handles, timers) lives in process for the lifetime of the container, as
required by NFR-2. The only durable artifacts are the per-job working trees and console
logs written under the single writable mount `/home/sandfab/work`.

The design reuses the proven structure of the prior "factory" code in this repo's git
history (commit `406f206`): a single FastAPI app, Pydantic request models, in-process
registries, a `sandfab.sh` plain-`podman` launcher, and an `ubuntu:22.04` Dockerfile that
creates a fixed uid/gid 1000 `sandfab` user and runs rootless with
`--userns=keep-id:uid=1000,gid=1000`. The container model is **derived from that launcher
but deliberately changed** to meet the new single-writable-mount intent; the concrete
departures are listed in "Container and filesystem" below. The engine itself departs from
the prior code in three ways the new intent requires: jobs run in parallel within a stage,
every job is PTY-backed with a bidirectional WebSocket terminal (replacing `ttyd`), and a
run freezes on timeout with `SIGSTOP` and resumes with `SIGCONT`.

## Technology stack (locked once approved)

- **Language/runtime:** Python 3.10 — the `python3` shipped by the `ubuntu:22.04` base
  image (`python3`/`python3-venv`). All syntax used here (`X | None`, `dict[str, T]`,
  `list[T]`, dataclasses, Pydantic v2) is valid on 3.10, so no newer interpreter is
  needed and none is installed.
- **Web framework:** FastAPI on Uvicorn (single worker, single event loop).
- **HTML:** server-rendered Jinja2 templates (`fastapi.templating.Jinja2Templates`).
- **Live terminals:** Starlette/FastAPI WebSockets, one per open job terminal.
- **Browser terminal:** `xterm.js` plus `xterm-addon-fit`, vendored as static assets (the
  container runs on a private network with no outbound internet, so no CDN).
- **PTY backend:** the Python standard library — `pty`, `os`, `fcntl`, `termios`,
  `struct`, `signal`, and `asyncio` (event-loop readers for PTY I/O;
  `asyncio.create_subprocess_exec` for the child process and its reaping). No third-party
  PTY package.
- **YAML parsing:** PyYAML with a custom loader (`DuplicateKeySafeLoader`, see "Pipeline
  definition") that raises on duplicate mapping keys.
- **Validation:** Pydantic v2 models.
- **Container:** Podman only, `ubuntu:22.04` base image (matching the prior Dockerfile).

`requirements.txt`: `fastapi`, `uvicorn[standard]`, `jinja2`, `pyyaml`, `pydantic`.
(`uvicorn[standard]` pulls in `websockets`.)

## Module layout

A small package rather than one file, because the PTY, engine, and web layers are each
large enough to test in isolation:

```
sandfab/
  __init__.py
  config.py        # constants and paths (WORK_ROOT, PIPELINE_ROOT, CONTROL_ROOT, timeout, port)
  states.py        # JobStatus and PipelineStatus enums
  models.py        # Pydantic PipelineDef/JobDef + load_pipeline_yaml() + DuplicateKeySafeLoader + name/path safety
  registry.py      # in-memory pipeline-definition and run registries; name-uniqueness
  pty_session.py   # PtySession: spawn bash on a PTY, read loop, tee, fan-out, resize, signals, reap, wait-detect
  runner.py        # RunState/StageState/JobState + the execution engine (sequencing, skip, timeout, resume)
  app.py           # FastAPI app: routes, WebSocket endpoint, templates, static mount, startup
  cli.py           # `python -m sandfab.cli` — run/list/resume against the local API
  templates/
    index.html     # pipeline list (landing page)
    pipeline.html  # stage/job graph + tabbed terminal panel
  static/
    app.css
    app.js         # polling for graph status, xterm wiring, tab manager
    vendor/xterm.js, xterm.css, xterm-addon-fit.js
tests/
  test_models.py
  test_registry.py
  test_runner.py
  test_pty_session.py
Dockerfile
sandfab.sh
requirements.txt
```

Entry point inside the container: `python -m uvicorn sandfab.app:app --host 0.0.0.0 --port 8000`.

## Pipeline definition and discovery

A pipeline definition is one `pipeline.yml` file. INTENT.md and the requirements leave the
discovery mechanism open (assumption A-3), and two viable approaches exist: (a) register a
definition by POSTing a file path to the API, or (b) scan a known directory. **Decision:
scan a definitions directory.** The engine scans `/home/sandfab/work/definitions/*.yml` at
startup and whenever the UI's "Reload definitions" action or `GET /api/definitions/reload`
is called. This keeps the landing page populated without a registration step, keeps every
input inside the single writable mount, and matches the GitLab mental model of "a file is
the pipeline." Each file defines exactly one pipeline; the pipeline name is the file's
`name:` field, not the filename.

### Schema: jobs as a list (fixes the duplicate-name and cross-stage-name problems)

The `pipeline.yml` schema (fixing assumption A-7) is GitLab-ish, with **`jobs` as a list of
objects, each carrying its own `name`** rather than a mapping keyed by job name:

```yaml
name: build-and-test          # globally unique pipeline name
stages:                       # ordered list, runs top to bottom
  - build
  - test
jobs:                         # list of jobs, each names itself and its stage
  - name: compile
    stage: build
    script:
      - make
  - name: lint
    stage: build
    script:
      - ./lint.sh
  - name: unit
    stage: test
    script:
      - ./run-tests.sh
```

This schema is chosen deliberately over a `jobs:` mapping for two reasons, both raised in
review:

- **A mapping cannot express or detect a duplicate job name.** `yaml.safe_load` silently
  collapses duplicate mapping keys (last value wins), so two jobs named `compile` under one
  mapping would parse as a single job and acceptance #3 would be unsatisfiable. With a list,
  two jobs with the same `name` in the same stage are both present in the parsed structure,
  so the loader sees them and can reject the file naming the duplicate.
- **A mapping forces global job-name uniqueness within the file, stricter than FR-2.** FR-2
  requires job names unique only *within their stage*. A list lets the same name appear in
  two different stages (e.g. a `lint` job in both `build` and `test`), which FR-2 permits;
  the loader enforces uniqueness per stage, matching FR-2 exactly.

The directory path `…/<stage>/<job>` stays unambiguous because a repeated job name always
sits under a different `<stage>` component.

Pydantic models in `models.py`:

- `JobDef`: `name: str`, `stage: str`, `script: list[str]` (each line a shell command).
- `PipelineDef`: `name: str`, `stages: list[str]`, `jobs: list[JobDef]`.

`StageDef` is derived, not written by the user; the loader groups jobs by stage after
parsing.

`load_pipeline_yaml(path) -> PipelineDef` parses the text with `yaml.load(text,
Loader=DuplicateKeySafeLoader)`, constructs the model (surfacing Pydantic validation
errors), and then runs the cross-field checks below. `DuplicateKeySafeLoader` subclasses
`yaml.SafeLoader` and overrides `construct_mapping` to raise `PipelineDefError` if any
mapping key repeats, so a duplicate `name:`/`stage:` *key within a single job object* (as
opposed to a repeated job in the list) is also caught rather than silently collapsed.

### Name/path safety (owned by `models.py`)

Every name that becomes a filesystem path component — pipeline `name`, each `stages[]`
entry, and each job `name` — is validated by a single helper `is_safe_name(s) -> bool` so
the rule is defined in exactly one place:

```python
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

def is_safe_name(s: str) -> bool:
    return (
        isinstance(s, str)
        and 1 <= len(s) <= 100
        and _NAME_RE.match(s) is not None
        and s not in {".", ".."}
    )
```

The leading character class **must** be a bare alphanumeric (`[A-Za-z0-9]`), not the full
set, so that `.`, `..`, `...`, `.hidden`, and `-flag` are all rejected. The explicit
`s not in {".", ".."}` is belt-and-suspenders: with the leading-alphanumeric anchor those
two strings already fail the regex, but naming them in the predicate makes the dangerous
cases impossible to reintroduce by a later regex tweak. A dot name reaching a path would be
catastrophic: a pipeline named `.` would make the re-run clear target
`/home/sandfab/work/pipeline/.` resolve to `/home/sandfab/work/pipeline`, deleting the
shared tree of *every* pipeline including concurrent runs; `..` would resolve to `WORK_ROOT`
itself. Both are now impossible at the validation layer, and the containment check below is
the second line of defense.

### Validation rules for the `pipeline.yml` input

Every rule is required (the field is mandatory) unless noted. On any failure the loader
raises `PipelineDefError(message)`; the whole file is rejected, nothing is registered, and
the message names the offending element.

- `name`: required, type `str`, must satisfy `is_safe_name` (length 1–100, leading
  alphanumeric, `[A-Za-z0-9._-]` thereafter, never `.`/`..`). The name becomes a directory
  component under the writable mount, so path separators, `..`, `.`, whitespace, and
  leading dots are rejected. Must be globally unique across all loaded definitions
  (duplicate → reject the second, naming the pipeline).
- `stages`: required, type `list[str]`, length ≥ 1, entries unique, each entry satisfies
  `is_safe_name`. Duplicate stage name → reject, naming the stage.
- `jobs`: required, type `list`, length ≥ 1.
- Each job's `name`: required, satisfies `is_safe_name`; the `(stage, name)` pair must be
  unique — two jobs with the same name in the same stage → reject, naming the job and its
  stage (acceptance #3). Two jobs with the same name in *different* stages are allowed.
- Each job's `stage`: required, must be a member of `stages` (otherwise reject, naming the
  job and the missing stage — acceptance #5).
- Each job's `script`: required, type `list[str]`, length ≥ 1, each line a non-empty
  string.
- Per-stage job count: after grouping, every stage must have between 1 and 5 jobs
  inclusive. A stage with 0 jobs (declared in `stages` but referenced by none) or more than
  5 is rejected, naming the stage (acceptance #2).

### Invariant ownership

- **Path-safety of names** is owned by `models.py` (the validation layer) through
  `is_safe_name`, because it is a property of the input and must hold before any path is
  ever constructed.
- **`WORK_ROOT` containment** is additionally owned by `pty_session.py` and `runner.py` as
  defense in depth. Before creating or deleting any tree the code constructs the exact
  intended path from `WORK_ROOT` and the validated names, then calls a single helper
  `assert_contained(candidate, expected)`:

  ```python
  def assert_contained(candidate: Path, expected: Path) -> Path:
      resolved = candidate.resolve()
      exp = expected.resolve()
      if resolved != exp:
          raise PathSafetyError(f"path {candidate} resolved to {resolved}, expected {exp}")
      if resolved == WORK_ROOT or WORK_ROOT not in resolved.parents:
          raise PathSafetyError(f"path {resolved} is not strictly under {WORK_ROOT}")
      return resolved
  ```

  The check compares the fully resolved path against the exact intended constructed path
  (not merely "`WORK_ROOT` is somewhere above it") **and** requires strict containment
  (`resolved != WORK_ROOT` and `WORK_ROOT in resolved.parents`). A `.`/`..` component can
  therefore never collapse a delete target onto a broader directory: if `is_safe_name` were
  ever bypassed, the resolved path would differ from the intended path and the operation is
  refused. Two layers check because a bug in name validation must never let a job create or
  delete outside its own subtree.
- **Global name uniqueness** and **one run per name** are owned by `registry.py`, the single
  place that mutates the registries.

## Execution engine

### State

`states.py`:

- `JobStatus`: `PENDING, RUNNING, WAIT, SUCCESS, FAILED, SKIPPED, TIMEDOUT`.
- `PipelineStatus`: `RUNNING, SUCCESS, FAILED, TIMEDOUT`.

A registered pipeline that has never run has no run object; the landing page shows it as
"not run". The four `PipelineStatus` values describe a *run*, satisfying FR-38, while the
definition registry tracks which pipelines exist.

`runner.py` dataclasses (plain mutable dataclasses, not Pydantic — they hold live
asyncio/PTY handles):

- `JobState`: `name`, `stage`, `script`, `status`, `pty: PtySession | None`,
  `exit_code: int | None`, `log_path: Path`, `work_dir: Path`, timestamps, and
  `started: asyncio.Event` (set by `start_stage` the moment the job's `PtySession` is
  created; used by a WebSocket opened on a still-`PENDING` job to wait for the job to begin —
  see "WebSocket terminal protocol").
- `StageState`: `name`, `status` (derived), `jobs: list[JobState]`.
- `RunState`: `pipeline_name`, `status`, `started_at`, `timeout_deadline: float`,
  `stages: list[StageState]`, `current_stage_index: int`, `task: asyncio.Task`,
  `timer: asyncio.Task`.

### Sequencing and parallelism

The per-stage work is split into two functions so that a *fresh* start and a *resume* share
one stage body but differ in whether they create PTYs:

- `start_stage(stage)` — **idempotent**: for each job in the stage whose `pty is None`
  (not yet started), set `RUNNING`, create its `PtySession` (which spawns the `bash -e`
  process), and set the job's `started` event (see "State"); a job that already holds a live
  `PtySession` is left untouched. Does not await. Idempotence is what lets resume call it on
  the in-flight stage to spawn only the jobs a timeout caught before they started, without
  respawning the revived ones (rev-3 finding 1).
- `await_stage(stage)` — `await asyncio.gather(*(run_job(j) for j in stage.jobs
  if j.status not in TERMINAL))`, where `TERMINAL = {SUCCESS, FAILED, SKIPPED}`. It awaits
  the `wait()` of whichever `PtySession` objects already exist on those jobs and never
  creates a new one. `run_job(job)` awaits `job.pty.wait()` (which returns the reaped
  `exit_code`), records it, and sets `SUCCESS` on exit 0 else `FAILED`.

`execute_run(run, start_index=0, resume_in_flight=False)` is an asyncio task. For each stage
from `start_index` (recording `run.current_stage_index = i` as it goes):

1. If a previous stage failed, mark this stage's jobs `SKIPPED` and continue (FR-8,
   acceptance #8).
2. Otherwise call `start_stage(stage)` in **all** cases, including the first stage of a
   resume (`resume_in_flight and i == start_index`). Because `start_stage` is idempotent, on
   a fresh stage it spawns every job, while on the in-flight stage of a resume it spawns only
   jobs still `PENDING` with `pty is None` — the ones a timeout during stage startup never
   started — and leaves the already-revived, `SIGCONT`'d `PtySession`s untouched. Then call
   `await_stage(stage)`. Jobs in a stage therefore start together and run in parallel (FR-5,
   acceptance #6); resume continues the *same* surviving processes rather than respawning
   them, while still recovering any job the timeout caught before it started (FR-25, finding
   1; see "Timeout and resume").
3. After the stage, the stage succeeds only if every job is `SUCCESS` (assumption A-4). Any
   `FAILED` job fails the stage; downstream stages are skipped.

Because `start_stage` is idempotent and `await_stage` skips jobs already in a terminal state
while awaiting the existing PTY of every non-terminal one, a resume that re-enters at an
in-flight stage neither respawns the jobs that were `SUCCESS` before the timeout nor discards
the frozen processes it just revived; `start_stage` meanwhile spawns any job the timeout left
`PENDING` with `pty is None`, so `await_stage` never awaits `wait()` on a `None` PTY. It then
waits for all non-terminal jobs in the stage to finish and proceeds to later stages.

The first non-zero exit fails the job because the script runs under `bash -e` (FR-7); the
design does not re-implement short-circuiting, it relies on the shell.

Because everything runs on one event loop, concurrent *different* pipelines are simply
multiple `execute_run` tasks; their `RunState` objects and directory trees are disjoint, so
they do not interfere (FR-19, NFR-4, acceptance #12). No locks are needed for the
registries since all mutation happens in event-loop callbacks on a single thread; the only
cross-thread boundary is the child reaping, which asyncio's child watcher marshals back
onto the loop (see "Process spawn and reaping").

### Concurrency control and re-run (FR-20, FR-21, acceptance #13, #14)

`registry.py` keeps `runs: dict[str, RunState]` keyed by pipeline name (one entry per name,
no history — FR-22). A run request for `name`:

- If `runs[name]` exists and its status is `RUNNING` or `TIMEDOUT`, the run is **in
  progress** (a `TIMEDOUT` run is resumable, not finished): block it. The API returns
  `409 Conflict` "pipeline '<name>' is already running"; the CLI prints the same and exits
  non-zero; the UI shows the message (acceptance #13).
- If `runs[name]` exists and its status is `SUCCESS` or `FAILED`, it is **finished**:
  starting again requires confirmation. The run endpoint takes `?confirm=true`. Without it,
  the API returns `409` with a `warning` body naming the pipeline; the UI shows the warning
  dialog "this will clear the previous run of `<name>`". With `confirm=true`, the engine
  deletes `/home/sandfab/work/pipeline/<name>/` and the control tree
  `/home/sandfab/work/.sandfab/<name>/` (each delete target first passed through
  `assert_contained` against its intended path — see "Invariant ownership"), then starts a
  fresh run (acceptance #14). On cancel the client simply does not send `confirm`, so
  nothing changes.
- If no run exists, start one.

The warning/clear flow applies only to finished runs (assumption A-6); a first run and a
blocked concurrent run never delete a tree.

### Directory layout per run

Two sibling trees under the writable mount, both cleared together on re-run:

- Data tree (the shared, user-visible state — FR-15, FR-17):
  `/home/sandfab/work/pipeline/<pipeline>/<stage>/<job>/` is each job's `cwd` and output
  dir. Jobs read earlier jobs' output by path across this tree; the engine never auto-copies
  (FR-16, acceptance #10).
- Control tree (engine-private, keeps the data tree clean):
  `/home/sandfab/work/.sandfab/<pipeline>/<stage>/<job>/` holds `script.sh` (the job's
  script lines) and `console.log` (the tee'd PTY output — FR-26, acceptance #20).

## PTY and terminal subsystem (`pty_session.py`)

`PtySession` owns one job's PTY and process.

### Process spawn and reaping

`master_fd, slave_fd = pty.openpty()`. Write the job's script lines to
`<control>/script.sh`. The child is spawned with **`asyncio.create_subprocess_exec`**
(chosen over `subprocess.Popen` specifically so the event loop owns reaping — see below):

```python
self._proc = await asyncio.create_subprocess_exec(
    "bash", "-e", str(script_path),
    stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
    cwd=str(job_data_dir),
    start_new_session=True,
    preexec_fn=_make_controlling_tty,
    env=_job_env(job_data_dir),
)
```

`start_new_session=True` makes CPython call `setsid()` in the child *before* it runs
`preexec_fn`, so the child is a new session and process-group leader by the time the hook
runs. `_make_controlling_tty` must therefore **not** call `os.setsid()` again — doing so
when the process is already a session leader raises `EPERM` and aborts the spawn. It does
**only** `fcntl.ioctl(0, termios.TIOCSCTTY, 0)` to make the already-open slave (fd 0) the
controlling terminal. After the spawn returns, close `slave_fd` in the parent and set
`master_fd` non-blocking with `os.set_blocking(master_fd, False)`.

Because `start_new_session=True`, `self._proc.pid` is the process-group id (`pgid`) of the
job; all signal fan-out uses `os.killpg(self._proc.pid, sig)`.

**Reaping and `wait()` — one model (resolves the prior cross-section conflict).**
`asyncio.create_subprocess_exec` wires the child to asyncio's child watcher, so the child is
reaped by the event loop and `self._proc.wait()` returns its real exit status with no manual
`waitpid`. `PtySession` exposes a single stable, re-awaitable completion signal:

```python
self._exited = asyncio.Event()
self.exit_code: int | None = None
self._reaper = asyncio.ensure_future(self._reap())

async def _reap(self):
    rc = await self._proc.wait()      # resolves only on true process exit
    self.exit_code = rc
    self._exited.set()

async def wait(self) -> int:
    await self._exited.wait()          # re-awaitable; safe after a cancelled await
    return self.exit_code
```

This fixes rev-2 finding 2 by stating exactly one rule and splitting two concerns that the prior
revision conflated:

- **`wait()` resolves on *process exit*, never on PTY EOF.** It is driven by
  `self._proc.wait()` (the reaped exit status), so `exit_code` is always populated before
  `wait()` returns — `run_job`'s "SUCCESS on 0 else FAILED" can never misfire on a
  successful job. A backgrounded grandchild that keeps the slave open therefore cannot hang
  the job's status, because status depends on the child exiting, not on the PTY reaching
  EOF.
- **Reader teardown happens on *PTY EOF*, independently.** The `master_fd` read loop
  (below) is removed and the fd closed when `os.read` returns empty/`OSError`, which is a
  separate event from process exit. Neither action triggers the other.
- **`wait()` is re-awaitable after cancellation.** It awaits an `asyncio.Event`, not the
  underlying `_proc.wait()` coroutine. When the timeout cancels `await_stage`'s in-flight
  `await wait()`, the `_reap` task and the Event are untouched, so on resume `await_stage`
  can `await wait()` again on the same `PtySession` and receive the eventual exit code. This
  is the exact contract the resume path in "Sequencing and parallelism" relies on.

Under `SIGSTOP` the child is stopped, not exited, so `_proc.wait()` stays pending and
`wait()` does not resolve — precisely what the frozen-then-resumed flow needs.

### Read loop and tee

`loop.add_reader(master_fd, self._on_readable)`. `_on_readable` does one non-blocking
`os.read(master_fd, 65536)`. On data it, in a single synchronous stretch with no `await`:
writes the chunk to `console.log` via `os.write(log_fd, chunk)` (unbuffered, so the file
length always reflects what has been emitted), and offers the chunk to every registered
subscriber queue (see "Subscriber fan-out and backpressure"). On `EOF`/`OSError` it removes
the reader and closes `master_fd` and `log_fd` — and does **nothing else**; it does not
resolve `wait()` (process exit does that, above). **Only EOF or an explicit `close()` closes
the PTY** — no other code path (cancellation, timeout) closes `master_fd`. There is no
artificial batching, so latency is one event-loop hop (NFR-3).

### Subscriber fan-out and backpressure

Each open WebSocket registers one bounded `asyncio.Queue(maxsize=QUEUE_MAX_CHUNKS)` plus a
running byte counter, with limits `QUEUE_MAX_CHUNKS = 2000` and `QUEUE_MAX_BYTES = 16 MiB`.
On each chunk the read loop calls `queue.put_nowait(chunk)` for every subscriber. If a
subscriber's queue is full (chunk cap hit) or its pending bytes would exceed the byte
budget — i.e. a stalled or disconnected-but-not-yet-detected browser tab that is not
draining — that subscriber is marked overflowed and **dropped**: its queue is discarded and
its WebSocket is closed with code `4408` ("terminal consumer too slow"). Dropping one slow
subscriber never blocks the read loop, never affects other subscribers of the same job, and
never affects the job process itself (the PTY keeps running and `console.log` keeps the full
record for a later reconnect). This bounds engine memory for a chatty job against a stalled
tab (rev-2 finding 5, NFR-4). The subscriber set is keyed per `PtySession`; a finished job has no
subscribers.

### Input

`write(data: bytes)` does `os.write(master_fd, data)`. Used by the WebSocket to forward
keystrokes (FR-27, acceptance #15).

### Resize

`resize(rows, cols)` validates `1 <= rows <= 1000` and `1 <= cols <= 1000` (out-of-range is
ignored) then
`fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))`
(FR-29, acceptance #18).

### Signals

`stop()` → `os.killpg(pgid, SIGSTOP)`; `cont()` → `os.killpg(pgid, SIGCONT)`; `kill()` →
`os.killpg(pgid, SIGKILL)`. Each wraps `ProcessLookupError` as a no-op. `stop()` deliberately
does **not** close `master_fd` and does not remove the reader, so the PTY stays alive across
a timeout (FR-24) and keeps buffering any trailing output.

### Job environment (`_job_env`)

`_job_env(job_data_dir)` returns a minimal, fully specified environment:

- `HOME = <job_data_dir>` — home (`/home/sandfab`) is read-only under the single-mount
  model, so pointing `HOME` into the writable job dir avoids spurious write failures from
  tools that touch `~`.
- `PWD = <job_data_dir>`.
- `TMPDIR = /tmp` — the container-local ephemeral tmpfs (see "Container and filesystem");
  tools such as `mktemp` need a writable temp dir, and this keeps transient scratch off the
  shared tree.
- `PATH = /usr/local/bin:/usr/bin:/bin:/opt/venv/bin` — the exact value (rev-2 finding 4), so
  common job tools (`make`, shell builtins resolved from `/bin`, scripts invoking
  system binaries) resolve and the demo path (acceptance #26) works; `/opt/venv/bin` is last
  so a job can call the bundled `python` if needed.
- `TERM = xterm-256color`.

The *engine* process's own `HOME` is set at the container level — see "Container and
filesystem".

### Wait-detection (best-effort, FR-32)

A periodic engine poll (every ~1 s) calls `is_waiting_on_input()`: read the foreground group
with `os.tcgetpgrp(master_fd)`, list pids in that group, and for each read `/proc/<pid>/stat`
field 3 (state) and `/proc/<pid>/wchan`. The `state` field **must** be parsed as
`state = line.rpartition(")")[2].split()[0]`, not `line.split()[2]` (rev-3 finding 3):
`/proc/<pid>/stat` has the form `pid (comm) state ppid …`, and `comm` may itself contain
spaces and `)` (a process that renamed itself), which would shift a naive whole-line split
and read the wrong token as the state. Splitting on the last `)` isolates the fixed-position
fields after `comm`. A job is reported WAIT when the foreground leader is in state `S`
(interruptible sleep) and its `wchan` names a tty read wait (`n_tty_read`, `tty_read`, or
`read_chan`). Any missing file or parse error is swallowed and treated as "not waiting". Because the job is non-interactive `bash`, bash does not enable job control,
so every command the script runs shares the leader's process group — `os.tcgetpgrp` returns
the foreground command's group reliably. These `/proc` entries are kernel-provided
pseudo-files read directly, needing no userspace tooling. This is explicitly heuristic and
may mislabel; the requirements accept that.

## WebSocket terminal protocol (`app.py`)

Endpoint `GET /ws/jobs/{pipeline}/{stage}/{job}` (upgraded). One socket per open terminal
(FR-29, acceptance #17); the browser opens a new socket per tab and the tab manager in
`app.js` keeps several live at once.

On connect the server resolves the `JobState` for `{pipeline}/{stage}/{job}`. **If no live
`JobState` exists** — the pipeline is registered but has never run, or the names do not
match any job, or a re-run cleared the old run out from under a stale browser tab — the
server accepts the upgrade, sends one error frame `{"type":"error","code":"no_job",
"message":"no live job for <pipeline>/<stage>/<job>"}`, and closes the socket with code
`4404` (rev-2 finding 6). The client treats `4404` as "this tab is gone" and shows a closed
terminal.

When a `JobState` exists it falls into one of two shapes, because a job that has not run has
no `PtySession` and no `console.log` on disk. **If `job.pty is None`** — a `PENDING`
later-stage job clicked before its stage starts, or a `SKIPPED` job whose stage never ran
(rev-3 finding 2) — there is nothing to replay, so the handler does **not** attempt to read
`console.log` (which does not exist) and registers no subscriber yet:

- If the job is `SKIPPED` (terminal, never ran): send one frame
  `{"type":"info","code":"no_output","message":"job was skipped and produced no output"}`,
  accept no input, and close the socket with code `4405` ("job produced no output").
- If the job is `PENDING`: send `{"type":"info","code":"pending","message":"job has not
  started"}`, keep the socket open, and `await` on `job.started` (raced against run
  teardown). When `start_stage` later creates the job's `PtySession` and sets `job.started`,
  the handler falls through into the live path below with an empty replay (`N = 0`). If
  instead the job becomes `SKIPPED` (its stage was skipped) or the run is cleared before it
  starts, `job.started` is set by the teardown path too; the handler re-reads the status,
  finds it is not `RUNNING`, and closes the socket with `4405` (skipped) or `4404` (run
  cleared). A `PENDING` job accepts no input until it reaches `RUNNING`.

Otherwise (`job.pty is not None`), the replay-to-live handoff is made atomic to avoid losing
or double-showing chunks for a running job: in a **single synchronous event-loop callback
with
no `await` in between**, the handler (1) captures `N = current byte length of console.log`
and (2) registers a fresh bounded subscriber `asyncio.Queue` on the job's `PtySession`.
Because the read loop (`_on_readable`) also runs as an event-loop callback on the same
single thread, it cannot interleave with this synchronous stretch, so every byte `≤ N` is in
`console.log[0:N]` and every byte `> N` is delivered through the queue — no chunk falls in
both or neither. After this stretch, the handler reads `console.log[0:N]` from disk (await)
and sends it as the replay/scrollback frame, then streams queued live chunks. Disk is the
replay source because it holds the full scrollback (FR-27); there is no separate in-memory
ring buffer. Then:

- If the job is `RUNNING` or `WAIT`: continue streaming live chunks and forward inbound
  frames to the PTY. Inbound frames are JSON:
  `{"type":"input","data":"<base64>"}` → `pty.write`, capped at 64 KB per frame (larger is
  rejected and logged at DEBUG); `{"type":"resize","rows":R,"cols":C}` → `pty.resize`.
- If the job is `SUCCESS` or `FAILED` (finished with a log): `N` is the full file size and
  no subscriber is registered; send the replay only and ignore all inbound frames
  (read-only — FR-28, acceptance #16). (`SKIPPED` is handled above, since a skipped job has
  `pty is None` and no log.)
- If the job is `TIMEDOUT` (frozen): register the subscriber and send replay, but accept no
  input until the run is resumed; the socket stays open so it begins streaming again after
  `SIGCONT`.
- If the subscriber is dropped for overflow (see "Subscriber fan-out and backpressure"), the
  socket is closed with code `4408`.

Graph status in the UI updates by polling `GET /api/pipelines/{name}` roughly once a second
(chosen over SSE for simplicity in a single-user tool); terminals use WebSockets for low
latency.

## Timeout and resume (FR-23–FR-25, acceptance #21, #22)

When a run starts, `execute_run` also starts a `timer` task that sleeps until
`started_at + TIMEOUT_SECONDS` (default 3600; made overridable only via the
`SANDFAB_TIMEOUT` env var for tests — no per-pipeline override, matching scope).
`execute_run` cancels `run.timer` in its `finally` block whenever it leaves the stage loop,
whether the run finished `SUCCESS`/`FAILED` or was cancelled by the timeout (a no-op if the
timer already fired or was cancelled), so a completed short run never leaves a sleeping timer
task alive until its deadline — without this these dangling tasks would accumulate on the
long-lived container (NFR-2, rev-3 finding 4). The guard below (fire only while the run is still
`RUNNING`) remains, so a timer that fires between loop exit and cancellation is still a
correct no-op. If the timer fires while the run is still `RUNNING`, the timer callback does,
in order:

1. Set run status `TIMEDOUT`.
2. For every job currently `RUNNING` or `WAIT`: set the job `TIMEDOUT` and call `pty.stop()`
   (`SIGSTOP`; the PTY and its reader are left in place). A job already `SUCCESS`/`FAILED`
   at this instant is left as-is (the edge case where a job finishes exactly as the timer
   fires).
3. Call `run.task.cancel()` on the `execute_run` task.

Because the frozen jobs are `SIGSTOP`-ped, their `wait()` cannot resolve (the process is
stopped, not reaped), so `await_stage`'s `asyncio.gather` cannot complete on its own;
`run.task.cancel()` is the mechanism that unwinds it. The `CancelledError` propagates up
through `gather` → `run_job` → `execute_run`. **It is a hard requirement of this design that
this cancellation path does not touch the PTYs**: `run_job` and `execute_run` must not
catch-and-clean, must not call `pty.kill()`/`close`, must not cancel the `_reap` task, and
must not remove `loop.add_reader`. The only code that closes a `master_fd` or removes its
reader is the EOF branch of `_on_readable` (or an explicit `close()` on tree clear). The
`RunState`, its `StageState`/`JobState` objects, every frozen `PtySession`, its `_reap` task,
and its `_exited` Event therefore survive the cancellation intact, ready for resume.

`resume(name)` (`POST /api/pipelines/{name}/resume`, CLI `resume`, `409` if the run is not
`TIMEDOUT`):

1. For each job currently `TIMEDOUT`: call `pty.cont()` (`SIGCONT`) and set it back to
   `RUNNING`. Their PTYs were never closed and their `_reap` tasks are still pending, so the
   same processes resume and will reap normally when they eventually exit.
2. Cancel any still-pending `timer` task left over from the timed-out segment (rev-3 finding 4),
   set the run status `RUNNING`, and start a fresh `timer` task with a new budget.
3. Start a new `execute_run` task with `start_index = run.current_stage_index` and
   `resume_in_flight=True`. As described under "Sequencing and parallelism", `start_stage`
   **is** called on that first stage but, being idempotent, spawns only jobs still `PENDING`
   with `pty is None` (any the timeout caught mid-startup) and leaves the revived
   `PtySession`s alone; `await_stage` then awaits the `wait()` of every non-terminal job —
   re-awaiting the revived ones (safe because `wait()` is a re-awaitable Event) and awaiting
   the freshly spawned ones — skipping any that were `SUCCESS` before the timeout, then the
   loop proceeds normally to later stages.

Open WebSockets resume streaming automatically because their PTYs were never closed; their
browsers re-enable input once the next status poll shows the job `RUNNING` again.

Resume design decision on the clock: the requirements are silent on whether the original
60-minute wall-clock continues after a resume. Continuing it would make a resumed run time
out again immediately, defeating "user can resume later," so **resume starts a new 60-minute
budget**. This refines assumption A-5 (the wall-clock is per active run segment, not paused
during WAIT within a segment).

## Web UI

Server-rendered with Jinja2 (NFR-1).

- `GET /` → `index.html`: the landing page lists every registered pipeline by name with its
  current run status (or "not run"), plus a Run button per pipeline and a "Reload
  definitions" button (FR-34, acceptance #23).
- `GET /pipelines/{name}` → `pipeline.html`: a GitLab-style stage/job graph (stages as
  columns left to right, jobs stacked within a stage, colored by status) and, below it, a
  tabbed panel. Clicking a job adds a tab whose body is an `xterm.js` terminal wired to the
  job's WebSocket; several tabs stay live and are switched without leaving the page (FR-35,
  FR-36, acceptance #17, #23). `app.js` owns the tab lifecycle, the fit addon on resize
  (sending a `resize` frame), and the ~1 s status poll that recolors the graph. A tab whose
  socket closes with `4404` or `4408` shows a closed-terminal notice rather than
  reconnecting.

## CLI (`sandfab/cli.py`, FR-10, acceptance #11)

`python -m sandfab.cli run <name> [--confirm]`, `list`, `resume <name>`. The CLI is a thin
client over the local HTTP API at `http://127.0.0.1:8000` (assumption A-2: same engine, not
a second executor), so UI and CLI trigger the identical code path. Exit code 0 on success,
non-zero on a 4xx/5xx, printing the API's message (so a blocked concurrent run or an
unconfirmed re-run surfaces the same text as the UI).

## Container and filesystem (FR-11–FR-14, NFR-5, acceptance #25)

`Dockerfile` (`ubuntu:22.04`): install the base `python3`, `python3-venv`, `bash`,
`ca-certificates`, and `procps`; create uid/gid 1000 user `sandfab` with home
`/home/sandfab`; create a venv at `/opt/venv`, `pip install -r requirements.txt` into it,
and put it on `PATH`; `COPY sandfab/ /opt/sandfab/`; `WORKDIR /home/sandfab`; `USER sandfab`;
default `CMD` runs Uvicorn on container port 8000. (`procps` is carried over from the prior
image for interactive debugging inside the container; wait-detection itself reads the
kernel's `/proc` pseudo-files directly and does not invoke `ps`/`top`.)

`sandfab.sh` is **derived from the prior launcher but changed** for the single-writable-mount
intent. Concrete departures from the prior `sandfab.sh`, so the implementer does not copy
the old behavior:

- Prior mounted the whole home as a named volume (`sandfab-home:/home/sandfab`) and was
  **not** `--read-only`. New: root filesystem is `--read-only`; the only writable persistent
  location is `sandfab-work:/home/sandfab/work`, plus small ephemeral tmpfses for `/tmp` and
  `/run` (see the FR-14 reconciliation below).
- Prior published **two** ports (8000 UI + 8001 `ttyd`) and ran `ttyd`. New: a **single**
  port (the FastAPI app; terminals are WebSockets on the same port), no `ttyd`.
- Prior required `SANDFAB_PASSWORD`. New: no password (single-user container, FR-31).
- Prior mounted a read-only `/host` dir. New: dropped; definitions live in the work volume.

Port selection reuses a single-port form of the prior `port_in_use` logic: `sandfab.sh`
picks the first free host port `P` in `[SANDFAB_PORT, 9000)` (default `SANDFAB_PORT=8000`),
publishes `P:8000`, and prints the chosen URL.

```
# P = first free port in [SANDFAB_PORT, 9000), default SANDFAB_PORT=8000
podman run -d --name sandfab \
  --userns=keep-id:uid=1000,gid=1000 --user 1000:1000 \
  --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,size=256m \
  --tmpfs /run:rw,nosuid,nodev,size=16m \
  -v sandfab-work:/home/sandfab/work \
  -p "$P":8000 \
  -e HOME=/home/sandfab/work \
  -e PYTHONDONTWRITEBYTECODE=1 \
  sandfab:latest
```

`--read-only` makes the whole root filesystem read-only; the single named volume at
`/home/sandfab/work` is the only persistent writable location (FR-14), with small tmpfses
only for `/tmp` and `/run`. The **engine process's own `HOME` is set to
`/home/sandfab/work`** (not the read-only `/home/sandfab`), so any library the engine or
Uvicorn uses that writes to `~` lands in the writable mount rather than hitting `EROFS`;
`config.py` also derives every engine path from `WORK_ROOT=/home/sandfab/work`, so all logs,
job dirs, and runtime files land there (NFR-5). `PYTHONDONTWRITEBYTECODE=1` keeps Python
from trying to write `__pycache__` into the read-only `/opt`. The container is not restarted
per pipeline/stage/job (FR-11): all jobs are plain child processes of the one engine process
(FR-12).

**FR-14 / acceptance #25 reconciliation for `/tmp` and `/run` (rev-2 finding 3).** FR-14 was
updated (user decision, 2026-12-01) to permit exactly this: a *container-local ephemeral
scratch tmpfs* MAY be mounted at `/tmp` (and `/run` if a tool requires it), distinct from the
one writable *persistent, shared* mount `/home/sandfab/work`. These two tmpfses are therefore
sanctioned by the requirements with specific limits that the design honors and states
plainly:

- They are **container-local only** — not host mounts, not named volumes. Nothing written
  there is shared with the host or with any other container.
- They are **ephemeral** — contents do not survive the container and are wiped on restart;
  they are not a durable location.
- They are **not a sanctioned sharing location** — the engine never writes pipeline outputs,
  logs, control files, or any cross-stage shared state to `/tmp` or `/run`. All of that lives
  under `/home/sandfab/work` only (NFR-5). `/tmp` exists purely for transient scratch by
  tools that assume a writable `/tmp` (e.g. `mktemp`), which is why jobs get
  `TMPDIR=/tmp`; `/run` is sized small for anything Uvicorn/bash needs at runtime.

This matches acceptance #25 as currently written: a job's writes to `/home/sandfab/work`
persist and are shared across stages; writes anywhere else on the read-only root fail with
`EROFS`; the one exception is transient writes to the container-local ephemeral `/tmp`/`/run`
tmpfs, which succeed but do not persist beyond the container and are not a sharing location.
The strict "only one writable location" reading from the earlier review no longer holds
because the requirement itself now carves out this ephemeral exception; the design makes the
boundary explicit rather than silent.

## Error handling

Each operation that can fail, its disposition, what the caller gets, and its log level:

| Operation | Failure | Recoverable? | Caller sees | Log |
| --- | --- | --- | --- | --- |
| Parse `pipeline.yml` | invalid YAML / duplicate mapping key | fatal for that file | definition not loaded; `/api/.../reload` reports the filename+error; UI shows it | WARNING |
| Validate definition | schema/cross-field rule fails (incl. unsafe name) | fatal for that file | same as above, message names the stage/job/name | WARNING |
| Register definition | duplicate global name | fatal for the 2nd | second file rejected, names the pipeline | WARNING |
| Start run | same-name run in progress | expected | `409` "already running" to UI/CLI | INFO |
| Start run | finished run, no `confirm` | expected | `409` warning body naming the pipeline | INFO |
| Clear tree on re-run | `assert_contained` rejects a target | fatal for the start | `500`, run not started, nothing deleted, no partial state registered | ERROR |
| Clear tree on re-run | `OSError` during delete | fatal for the start | `500`, run not started, no partial state registered | ERROR |
| Spawn job (`bash` exec) | `OSError`/`FileNotFoundError` | fatal for the job | job → FAILED, message written to its log and streamed; stage fails | ERROR |
| Job process | non-zero exit | expected (not an error) | job → FAILED via `bash -e`; downstream SKIPPED | INFO |
| Write `console.log` | `OSError` (e.g. mount full) | recoverable | streaming continues; a one-line banner is streamed to the terminal | ERROR (once per job) |
| WebSocket connect | no live `JobState` for the path | expected | error frame `code:"no_job"`, socket closed `4404` | DEBUG |
| WebSocket connect | job `SKIPPED` / `pty is None` with no `console.log` | expected | `info` frame `code:"no_output"`, no replay read, socket closed `4405` | DEBUG |
| WebSocket connect | job `PENDING` (not started) | expected | `info` frame `code:"pending"`; socket kept open, awaits `job.started`, then streams or closes `4405`/`4404` | DEBUG |
| WebSocket | client disconnect | recoverable | subscriber dropped; PTY keeps running | DEBUG |
| WebSocket | subscriber queue overflow (slow/stalled tab) | recoverable | that socket closed `4408`; job and other tabs unaffected | DEBUG |
| Inbound WS frame | malformed JSON / oversized | recoverable | frame ignored | DEBUG |
| Wait-detect | `/proc` read/parse error | recoverable | treated as "not waiting" (stays RUNNING) | DEBUG |
| Timeout fires | — | expected | run → TIMEDOUT; `execute_run` cancelled; PTYs kept | INFO |
| `execute_run` cancellation | `CancelledError` via `gather` | expected | task unwinds without closing PTYs/readers/`_reap` | DEBUG |
| `SIGSTOP`/`SIGCONT`/`SIGKILL` | `ProcessLookupError` (pid gone) | recoverable | no-op | DEBUG |
| Resume | run not TIMEDOUT | expected | `409` | INFO |
| Path containment check | resolved path ≠ intended / escapes `WORK_ROOT` | fatal | `500`, operation refused | ERROR |

Logs go to Uvicorn's stderr (captured by `podman logs`); nothing is logged outside the
container's normal streams, and no job content is logged at INFO or above (it already lives
in `console.log`).

## Testability

- **Unit (no container needed):** `models.py` validation — every rule above including
  `is_safe_name` rejecting `.`/`..`/`...`/`.hidden`/`-flag`/whitespace/`/`, the 1–5
  job-count bounds, missing-stage reference, duplicate `(stage, name)`, the same name allowed
  across stages, and `DuplicateKeySafeLoader` rejecting duplicate mapping keys (acceptance
  #2, #3, #4, #5); `assert_contained` refusing a target whose resolved path differs from the
  intended path or is not strictly under `WORK_ROOT`; `registry.py` run-state machine — the
  block/warning/clear decision table (acceptance #13, #14) with runs stubbed; `runner.py`
  stage sequencing and skip propagation, plus `await_stage` skipping terminal jobs and the
  resume path re-awaiting existing PTYs without respawning (acceptance #6, #7, #8, and the
  resume contract) with `PtySession` mocked, including the rev-3 finding-1 case — `start_stage` is
  idempotent, so a resume whose in-flight stage mixes revived (`pty` set) and never-started
  (`pty is None`, `PENDING`) jobs spawns only the latter and `await_stage` never awaits
  `wait()` on a `None` PTY; the wait-detection parser fed synthetic `/proc/<pid>/stat` and
  `wchan` strings, including a `comm` value containing spaces and `)` to prove the
  `rpartition(")")`-based parse reads the correct state field (rev-3 finding 3); that `execute_run`
  cancels `run.timer` on normal completion so no sleeping timer task lingers (rev-3 finding 4); the
  subscriber backpressure logic (a full/over-byte queue drops that subscriber and leaves
  others intact).
- **Integration (Linux PTY, run in the image or Linux CI):** `PtySession` spawning real
  `bash -e` over a short script — verify `wait()` returns the real exit code (reaped via the
  asyncio child watcher, not EOF), that a backgrounded grandchild holding the slave open does
  not hang `wait()`, that `console.log` matches streamed output, that
  `start_new_session`/`TIOCSCTTY` spawns succeed (no `EPERM`), and that `TIOCSWINSZ` takes
  effect (acceptance #15, #18, #20); a full tiny two-stage pipeline verifying parallel start,
  sequential stages, and a second-stage job reading a file a first-stage job wrote by path
  (acceptance #10); timeout → `SIGSTOP` + `run.task.cancel()` with PTYs still open and
  `wait()` still pending, then resume → `SIGCONT` with the *same* process finishing (its
  `_exited` Event re-awaited) and a prior-`SUCCESS` job in the stage not re-running
  (acceptance #21, #22); a WebSocket client asserting atomic replay-then-live (no
  lost/duplicated chunk) for a running job, replay-only for a finished one, a `4404` close
  for an unknown job, and the rev-3 finding-2 branches — a socket opened on a `SKIPPED` job (no
  `console.log`) sends the `no_output` frame and closes `4405` without raising
  `FileNotFoundError`, and a socket opened on a `PENDING` job stays open and begins streaming
  with an empty replay once the job starts (acceptance #15, #16).
- **Acknowledged hard-to-test:** WAIT detection is racy by nature, so only its parser is
  unit-tested and the behavior is documented best-effort, consistent with FR-32. The
  end-to-end demo path (acceptance #26) is a manual checklist against the running container
  rather than an automated test.

## Edge cases

- A stage listed in `stages:` with no job pointing at it is a zero-job stage → rejected at
  load, not an empty-but-valid stage.
- A job whose PTY produces output after the process exits (a backgrounded grandchild
  holding the slave open): the master is read until EOF, but `wait()` has already resolved
  on process exit, so the job's status is settled regardless of when (or whether) the PTY
  reaches EOF. The reader is torn down whenever EOF arrives; a lingering writer cannot hang
  the job's status.
- A pipeline/stage/job named `.`, `..`, or with a leading dot: rejected at load by
  `is_safe_name`; it can never become a path component, so the re-run clear can never
  collapse onto a broader directory (rev-2 finding 1).
- Re-running while a WebSocket is still open on the old run: clearing the tree calls
  `close()` on those PTYs; the sockets receive EOF and the browser tab shows a closed
  terminal. The new run creates fresh PTYs; a stale tab that reconnects to the cleared job
  gets a `4404` close. The graph repaints to PENDING on the next poll.
- Clicking a job that has not produced output: a `PENDING` later-stage job (clicked while an
  earlier stage runs) opens a socket that stays open and begins streaming once the job starts;
  a `SKIPPED` job opens a socket that sends a "no output" notice and closes (`4405`). Neither
  reads a `console.log` (none exists), so no `FileNotFoundError` can break the tab (rev-3 finding 2).
- A timeout that fires during stage startup: some jobs in the current stage are already
  `RUNNING` (then `TIMEDOUT`) while others never spawned and stay `PENDING` with `pty=None`.
  Resume calls the idempotent `start_stage` on that stage, which spawns only the `PENDING`
  jobs and reuses the revived sessions, so no job is awaited on a `None` PTY (rev-3 finding 1).
- A timeout that fires exactly as a job finishes: the timer checks each job's live status
  before stopping it, so an already-`SUCCESS`/`FAILED` job is not marked `TIMEDOUT`, and
  resume's `await_stage` skips it rather than re-running it.
- Two definition files declaring the same `name`: first loaded wins, second is rejected;
  load order is sorted by filename so the outcome is deterministic.
- The same job name reused in two different stages: allowed by FR-2; both jobs get distinct
  directories because `<stage>` differs.
- A job that writes a huge amount to stdout: `console.log` grows unbounded on disk (v1 does
  no rotation, consistent with manual-cleanup scope); replay reads the file up to the
  captured length `N`, and live streaming is per-chunk through bounded subscriber queues, so
  engine memory stays flat even if a tab stalls (the slow tab is dropped with `4408`).
- Container restart while a run is active: in-process state is lost by design (NFR-2); the
  trees on disk remain for manual inspection, the ephemeral `/tmp`/`/run` tmpfses are wiped,
  and the pipeline shows as "not run" until started again.

## Responses to design-review findings (revision 4)

This is revision 4, responding to the revision-3 review (`design-review.json`: verdict
CHANGES_REQUESTED, 0 HIGH, 2 MEDIUM, 2 NIT). That review re-checked all six revision-2
findings as **Closed** and raised four new findings on what the revision-3 changes
introduced. All four are addressed below (none backlogged); each change is aligned with the
current `01-requirements.md`.

### New findings from the revision-3 review

1. **[MEDIUM] Resume unconditionally skips `start_stage` for the in-flight stage; a timeout
   during stage startup leaves `PENDING` jobs with `pty=None` and crashes resume —
   ADDRESSED.** `start_stage` is now defined as **idempotent**: it starts only jobs whose
   `pty is None` and leaves live `PtySession`s untouched (see "Sequencing and parallelism").
   The resume path no longer skips `start_stage` for the in-flight stage; it calls it
   unconditionally, so any job the timeout caught mid-startup (still `PENDING`, `pty=None`) is
   spawned on resume while the revived, `SIGCONT`'d sessions are reused. `await_stage` then
   awaits `wait()` on every non-terminal job and can never await on a `None` PTY, so the
   `AttributeError` crash is gone. `resume(name)` step 3 and the unit-test plan were updated
   to match.

2. **[MEDIUM] WebSocket terminal for `PENDING` and `SKIPPED` jobs is unspecified and would
   fail reading a nonexistent `console.log` — ADDRESSED.** "WebSocket terminal protocol" now
   branches on `job.pty is None` before any disk read, so `console.log` is never opened for a
   job that never ran (no `FileNotFoundError`). A `SKIPPED` job gets a `no_output` info frame
   and a `4405` close; a `PENDING` job gets a `pending` info frame, the socket stays open and
   awaits a new `job.started` event (added to `JobState`), then falls through to the live path
   with an empty replay once `start_stage` starts the job — or closes `4405`/`4404` if it is
   skipped or the run is cleared first. Two new rows were added to the error-handling table
   and an integration test covers both branches.

3. **[NIT] `/proc/<pid>/stat` field-3 parsing is fragile for `comm` values containing spaces
   or parentheses — ADDRESSED.** "Wait-detection" now specifies the parse as
   `state = line.rpartition(")")[2].split()[0]` rather than `line.split()[2]`, so a `comm`
   containing spaces or `)` cannot shift the state field. The parser unit test feeds such a
   `comm` to prove it.

4. **[NIT] The timeout `timer` task is never cancelled on normal run completion —
   ADDRESSED.** `execute_run` now cancels `run.timer` in its `finally` block on every exit
   from the stage loop (a no-op if the timer already fired), and `resume(name)` cancels any
   still-pending timer before starting a fresh one, so completed short runs leave no sleeping
   timer tasks accumulating on the long-lived container. The late-fire guard (fire only while
   the run is `RUNNING`) is retained as belt-and-suspenders.

### Earlier findings (carried forward, still addressed)

The revision-2 review's six findings were addressed in revision 3 and re-checked **Closed** by
the revision-3 review; their fixes are unchanged here. The revision-1 review (11 findings) was
fully addressed in revision 2. Note that FR-14 and acceptance #25 were revised after the
revision-2 review to sanction a container-local ephemeral `/tmp`/`/run` tmpfs.

For the record, the revision-2 responses (each re-checked **Closed** by the revision-3
review) were:

1. **[HIGH] Path-safety regex does not reject `.`, `..`, or leading-dot names — ADDRESSED.**
   The name rule is now a single `is_safe_name` helper whose regex requires a leading
   alphanumeric (`^[A-Za-z0-9][A-Za-z0-9._-]*$`) and which additionally rejects `{".",".."}`
   explicitly; it governs pipeline, stage, and job names. The defense-in-depth containment
   check is hardened to `assert_contained`, which requires the resolved path to equal the
   exact intended constructed path **and** to be strictly under `WORK_ROOT` (`resolved !=
   WORK_ROOT` and `WORK_ROOT in resolved.parents`). A dot component can no longer collapse a
   delete target onto `…/pipeline` or `WORK_ROOT`. See "Name/path safety" and "Invariant
   ownership".

2. **[MEDIUM] `wait()`/`exit_code` semantics conflict and reaping unspecified — ADDRESSED.**
   The design now states exactly one model in "Process spawn and reaping": the child is
   spawned with `asyncio.create_subprocess_exec` so the asyncio child watcher reaps it;
   `wait()` resolves on *process exit* (driven by `self._proc.wait()`, with `exit_code` set
   before it returns), reader teardown happens independently on *PTY EOF*, and `wait()` is a
   re-awaitable `asyncio.Event` so `await_stage` can re-await it after a timeout-cancelled
   await on resume. The earlier contradiction (EOF vs process exit) is resolved in favor of
   process exit, and the edge case is reworded to match.

3. **[MEDIUM] Writable `/tmp` and `/run` contradict FR-14 / acceptance #25 — ADDRESSED
   (reconciled to the updated requirement).** FR-14 and acceptance #25 were revised (user
   decision, 2026-12-01) to explicitly permit a container-local ephemeral `/tmp` (and
   `/run`) tmpfs distinct from the single persistent shared mount. The design no longer
   leaves this silent: the new "FR-14 / acceptance #25 reconciliation" subsection states that
   `/tmp` and `/run` are container-local, ephemeral, not host mounts, and not a sanctioned
   sharing location, and that the engine writes all persistent/shared state only under
   `/home/sandfab/work`. Jobs get `TMPDIR=/tmp` for transient scratch. This matches the
   requirement as now written rather than the stricter earlier reading.

4. **[NIT] `_job_env()` "minimal PATH" underspecified — ADDRESSED.** The exact value is now
   stated: `PATH=/usr/local/bin:/usr/bin:/bin:/opt/venv/bin`, with the rest of the job
   environment (`HOME`, `PWD`, `TMPDIR`, `TERM`) fully specified in "Job environment".

5. **[NIT] Subscriber queues unbounded — ADDRESSED.** "Subscriber fan-out and backpressure"
   bounds each subscriber queue (`QUEUE_MAX_CHUNKS = 2000`, `QUEUE_MAX_BYTES = 16 MiB`) and
   drops a stalled subscriber (closing its socket with `4408`) on overflow, so one slow tab
   cannot grow engine memory and cannot affect the job or other tabs.

6. **[NIT] WebSocket connect for a nonexistent/never-run job unspecified — ADDRESSED.** The
   WebSocket protocol now specifies that when no live `JobState` exists for
   `{pipeline}/{stage}/{job}` (never run, unknown names, or a stale tab after a re-run
   cleared the old run), the server sends an `{"type":"error","code":"no_job"}` frame and
   closes the socket with code `4404`; this is also in the error-handling table.
