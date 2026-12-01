# sandfab v1 — Design Review (revision 4)

Reviewed `02-design.md` (revision 4) against `01-requirements.md`. This is a revision: the
prior `design-review.json` (revision 3, verdict CHANGES_REQUESTED, 0 HIGH + 2 MEDIUM + 2
NIT) is re-checked below, then the revision-4 changes are reviewed for new problems.

The design's claims about the prior "factory" source were re-verified directly against the
tree at commit `406f206` (`Dockerfile`, `sandfab.sh`, `factory/app.py`,
`factory/requirements.txt`). CPython's spawn ordering (`setsid` from `start_new_session`
running before `preexec_fn`) was checked against the documented child-exec sequence.

**Verdict: CHANGES_REQUESTED** (0 HIGH, 3 MEDIUM, 2 NIT).

---

## Re-check of prior (revision-3) findings

| # | Prior severity | Status | Evidence in revision 4 |
| --- | --- | --- | --- |
| 1 | MEDIUM | **Closed** | `start_stage` is now defined idempotent (spawns only jobs with `pty is None`, leaves live `PtySession`s untouched) and `execute_run` step 2 calls it on **all** stages including the in-flight stage of a resume. Traced the resume path: revived `TIMEDOUT`→`RUNNING` jobs keep their PTY and are skipped by `start_stage`; any job the timeout left `PENDING`/`pty=None` is spawned; `await_stage` gathers `run_job` over every non-terminal job, so it never awaits `wait()` on a `None` PTY. `SUCCESS`-before-timeout jobs stay terminal and are skipped. The `AttributeError` crash is gone. |
| 2 | MEDIUM | **Closed** (one residual gap, see new Finding 1) | "WebSocket terminal protocol" now branches on `job.pty is None` before any disk read, so `console.log` is never opened for a job that never ran. `SKIPPED` → `no_output` frame + `4405`; `PENDING` → `pending` frame, socket kept open awaiting `job.started`, then falls through to the live path. Two error-table rows added. The branch coverage closes the original finding; a new wiring gap in the teardown side of this same mechanism is raised below as Finding 1. |
| 3 | NIT | **Closed** | "Wait-detection" now specifies `state = line.rpartition(")")[2].split()[0]`, and the unit-test plan feeds a `comm` containing spaces and `)` to prove it. |
| 4 | NIT | **Closed** | `execute_run` cancels `run.timer` in its `finally` on every exit from the stage loop (no-op if already fired), and `resume` cancels any pending timer before starting a fresh one. The late-fire "only while RUNNING" guard is retained. Checked the timeout re-entrancy: the timer task has already finished its callback (which called `run.task.cancel()`) by the time `execute_run`'s `finally` cancels it, so the double-cancel is a harmless no-op. |

All four prior findings are **Closed**. The revision then introduces or leaves open the
problems below.

---

## New findings

### 1. [MEDIUM] The `PENDING` WebSocket path waits on `job.started`, but no section specifies that the skip/clear teardown sets it — the socket hangs forever

**Where:** "WebSocket terminal protocol" (`PENDING` branch) vs. "Execution engine →
Sequencing and parallelism" step 1 (skip) and "Concurrency control and re-run" (tree clear);
`JobState.started`.

The WebSocket handler for a `PENDING` job keeps the socket open and `await`s
`job.started`, then asserts: *"If instead the job becomes `SKIPPED` (its stage was skipped)
or the run is cleared before it starts, `job.started` is set by the teardown path too."* But
`started` is defined as being set in exactly one place — *"set by `start_stage` the moment
the job's `PtySession` is created."* The skip branch (step 1: "mark this stage's jobs
`SKIPPED` and continue") and the re-run clear flow never set `started`. A `SKIPPED` job never
reaches `start_stage`, so nothing ever sets its `started` event, and a socket opened on a
later-stage job that is then skipped (a normal flow under acceptance #8) `await`s forever
instead of receiving the `4405` close the design promises. The same hang applies to a
`PENDING` job whose run is cleared out from under it (the design promises a `4404` there).

**Fix:** Make the teardown paths set the event the handler waits on. In `execute_run` step 1,
when marking a job `SKIPPED`, also `job.started.set()`. In the tree-clear/run-cancel path
(registry clear and `run.task` teardown), `job.started.set()` for every job still `PENDING`
with `pty is None`. State in "State" that `started` is set either when the `PtySession` is
created **or** when the job reaches a terminal state without starting, so a waiter is always
released.

### 2. [MEDIUM] The run's terminal status (SUCCESS / FAILED) is never assigned anywhere

**Where:** "Execution engine → Sequencing and parallelism" (`execute_run` steps 1–3 and its
`finally`); "States".

`execute_run` starts with `run.status = RUNNING` and the design specifies the TIMEDOUT
transition (timer callback) and the resume transition back to RUNNING, but it never states
where or when a run becomes `SUCCESS` or `FAILED`. The stage loop computes per-stage success
("the stage succeeds only if every job is `SUCCESS`") and skips downstream stages, yet no
step sets `run.status`. Other sections *refer* to the terminal status ("whether the run
finished `SUCCESS`/`FAILED`", the re-run table's "status is `SUCCESS` or `FAILED`") as if it
exists, but nothing produces it. Acceptance #26 requires the final pipeline status to be
shown; as written an implementer has no specified point to set it. The subtlety that makes
this worth pinning down: it cannot simply go in the existing `finally`, because that same
`finally` runs on the timeout-driven `CancelledError` and would overwrite `TIMEDOUT`.

**Fix:** After the stage loop completes normally, set `run.status = FAILED` if any stage
failed (any job `FAILED`), else `SUCCESS`. Guard the assignment on `run.status == RUNNING`
so the timeout path (which already set `TIMEDOUT` and cancelled the task) is never
overwritten — i.e. the terminal-status write belongs on the normal-completion path under a
`status == RUNNING` check, not unconditionally in `finally`.

### 3. [MEDIUM] The Dockerfile installs no `make`/build tools, but the job-env rationale and the example `pipeline.yml` depend on `make`

**Where:** "Container and filesystem" (Dockerfile package list) vs. "Job environment
(`_job_env`)" and the example `pipeline.yml` in "Pipeline definition and discovery".

The revision-4 Dockerfile is specified to "install the base `python3`, `python3-venv`,
`bash`, `ca-certificates`, and `procps`" — a deliberately minimal set, dropping the prior
image's `build-essential`. `ubuntu:22.04` base does not ship `make`. Yet `_job_env` justifies
its `PATH` with *"so common job tools (`make`, …) resolve and the demo path (acceptance #26)
works,"* and the design's own example pipeline runs `- make`. A demo authored from the design
example would fail with `make: command not found`, so the design contradicts itself about
what the container can run.

**Fix:** Pick one and state it. Either add `make`/`build-essential` (and any other tools the
demo script invokes) to the Dockerfile package list, or drop `make` from the `_job_env`
rationale and the example `pipeline.yml`, replacing the example script with commands that use
only installed tools (e.g. `python`, shell builtins, `echo`/redirection for the
stage-to-stage sharing demo). Whichever is chosen, keep the Dockerfile package list and the
acceptance-#26 demo script in agreement.

### 4. [NIT] WAIT-state transitions and the poll's job scope are unspecified

**Where:** "PTY and terminal subsystem → Wait-detection."

The design says the ~1 s poll "reports WAIT" when a job's foreground leader is in a tty
read-wait, but never states who writes `JobStatus.WAIT`, when a job flips back to `RUNNING`
once it is no longer blocked, or which jobs the poll scans. Left unscoped, a naive poll could
touch a `TIMEDOUT` (SIGSTOP, state `T`) or terminal job.

**Fix:** State that the poll considers only jobs currently `RUNNING` or `WAIT`, sets `WAIT`
when the heuristic detects a tty read-wait and reverts to `RUNNING` when it does not, and
never changes a `PENDING`, `TIMEDOUT`, `SUCCESS`, `FAILED`, or `SKIPPED` job.

### 5. [NIT] The `PENDING` fall-through uses a hardcoded "empty replay (N = 0)" instead of the atomic current-length capture

**Where:** "WebSocket terminal protocol" (`PENDING` → fall-through to the live path).

When a `PENDING` socket wakes on `job.started` and "falls through into the live path below
with an empty replay (`N = 0`)", a literal `N = 0` can drop output written between the
`started` event firing and the subscriber being registered: those bytes are neither in the
(empty) replay nor in the queue. The live path was designed with an atomic
capture-N-then-register-subscriber stretch precisely to avoid this.

**Fix:** On fall-through, run the same atomic stretch as any live connection — capture
`N = current byte length of console.log` and register the subscriber in one `await`-free
callback — rather than assuming `N = 0`. In the common case `N` is 0 anyway, but a job that
emitted a first line before the handler resumed is then replayed correctly.

---

## Verified Assumptions

Verified against the tree at commit `406f206` (it contains the factory source) and the
documented CPython behavior:

- **Prior `Dockerfile` is `FROM ubuntu:22.04`** (whose `python3`/`python3-venv` is Python
  3.10) — TRUE. The "Python 3.10, no newer interpreter" stack line is sound.
- **Prior image creates uid/gid 1000 `sandfab`, home `/home/sandfab`, runs rootless with
  `--userns=keep-id:uid=1000,gid=1000 --user 1000:1000`** — TRUE (`groupadd -g 1000` /
  `useradd -u 1000 -g 1000 -m`; `sandfab.sh up`).
- **Prior `sandfab.sh` mounts the whole home as `sandfab-home:/home/sandfab`, is not
  `--read-only`, publishes TWO ports (8000 factory + 8001 `ttyd`) and runs `ttyd`, requires
  `SANDFAB_PASSWORD` (default `gehealthcare`), and mounts `/host:ro`** — TRUE. Every one of
  the revision's enumerated "departures from the prior launcher" matches the real file.
- **Prior port logic picks the first free consecutive pair in `[SANDFAB_PORT, 9000)`**
  (`free_port_pair`, `PORT_MAX=9000`, `port_in_use` via `ss`) — TRUE; the single-port
  `[SANDFAB_PORT, 9000)` scan is a faithful single-port adaptation.
- **Prior `factory/requirements.txt` is only `fastapi` + `uvicorn`** — TRUE; the added deps
  (`uvicorn[standard]`, `jinja2`, `pyyaml`, `pydantic`) are correctly treated as new, and
  `uvicorn[standard]` does pull in `websockets`.
- **Prior `factory/app.py` uses Pydantic `BaseModel`s (lines 16, 54+), an in-process
  `PIPELINES` dict (234), `asyncio.create_subprocess_exec(..., start_new_session=True)`
  (484, 490), and `os.killpg(proc.pid, sig)` wrapped as a `ProcessLookupError` no-op
  (288–289)** — TRUE. This is exactly the spawn/signal model the revision builds on;
  `start_new_session=True` makes `proc.pid` the pgid, so `os.killpg(proc.pid, …)` targets the
  job's group as the design states.
- **Prior Dockerfile installs `procps` and `ttyd`** — TRUE; consistent with keeping `procps`
  and replacing `ttyd` with WebSockets.
- **CPython runs `setsid()` (from `start_new_session=True`) before `preexec_fn`** — TRUE per
  the child-exec sequence, so the design's requirement that `preexec_fn` must **not** re-call
  `setsid()` (EPERM) and do only `TIOCSCTTY` on fd 0 is correct feasibility reasoning.
- **FR-14 and acceptance #25 were revised to sanction a container-local ephemeral `/tmp`
  (and `/run`) tmpfs** — VERIFIED in `01-requirements.md`; the reconciliation subsection
  matches the updated text, so prior finding 3 is legitimately closed.

## Unverified / Wrong Assumptions

- **CONTRADICTED by the engine spec (Finding 1):** "`job.started` is set by the teardown path
  too." No section wires the skip or run-clear teardown to set `started`; only `start_stage`
  sets it, so a `PENDING` socket on a job that is skipped or cleared hangs rather than closing.
- **ABSENT (Finding 2):** the run reaching `SUCCESS`/`FAILED`. Multiple sections reference
  these terminal states, but no step assigns `run.status` to either.
- **WRONG (Finding 3):** "common job tools (`make`, …) resolve and the demo path works." The
  revision-4 Dockerfile package list omits `make`/`build-essential`, which `ubuntu:22.04` base
  does not provide, so `make` would not resolve.
- **UNPROVABLE from source, runtime heuristic (non-blocking):** `os.tcgetpgrp(master_fd)`
  reliably yields the foreground command's process group for non-interactive `bash`, and the
  `/proc/<pid>/stat` + `wchan` inspection correctly identifies a tty read-wait. Plausible and
  explicitly best-effort (FR-32), so not blocking; the parse correctness (prior NIT 3) is now
  specified and the state-transition scope is raised as Finding 4.
