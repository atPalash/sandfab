# sandfab v1 — Requirements

## Summary

sandfab is a from-scratch CI engine that imitates the look and behavior of GitLab CI without involving any real GitLab. The entire system — engine, web UI, and all jobs — runs as processes inside a single long-lived Podman container that serves its own web UI on a published port. Pipelines are defined in a GitLab-ish `pipeline.yml` (ordered stages, jobs with scripts), triggered manually from the UI or CLI, and executed with jobs running in parallel within a stage and stages running sequentially. Every job is PTY-backed with live, interactive, bidirectional terminals in the browser. A shared per-pipeline working tree under one writable mount lets a later stage consume an earlier stage's output by path. The v1 demo target: open the browser, see the pipeline list, click Run, watch jobs move through their states with live interactive terminals, see a later stage consume an earlier stage's output, and see the final pipeline status — including a 60-minute timeout that freezes a run as TIMEDOUT and can be resumed.

The source of truth for scope is INTENT.md (v1 Intent) in the repo root. These requirements restate that intent in testable form. Where INTENT.md is silent on a detail needed to implement, this document infers a reasonable requirement and marks it as an assumption.

## Functional Requirements

### Pipeline definition
- FR-1. A pipeline is defined by a `pipeline.yml` in GitLab-ish shape: an ordered `stages:` list and a set of jobs. Each job names its `stage` and carries a `script:` that is a list of shell command lines.
- FR-2. Pipeline, stage, and job each have a name. Pipeline names are unique globally; stage names are unique within their pipeline; job names are unique within their stage.
- FR-3. A stage has between 1 and 5 jobs (inclusive).
- FR-4. Every job references a stage that exists in the `stages:` list.

### Execution model
- FR-5. Jobs within the same stage run in parallel.
- FR-6. Stages run sequentially; a stage starts only after the previous stage has fully succeeded (all its jobs SUCCESS).
- FR-7. Each job runs as `bash -e` over its `script:` lines, on its own PTY. The first non-zero exit fails the job.
- FR-8. A failed job fails its stage. When a stage fails, all downstream stages (and their jobs) are marked SKIPPED and do not run.
- FR-9. There is no `allow_failure` concept in v1.

### Trigger
- FR-10. A pipeline is started by a manual Run action, available both as a button in the UI and as an equivalent CLI action.

### Container and filesystem
- FR-11. The system uses Podman only. One long-lived container is started once and kept running; the engine does not spawn a new container per pipeline, stage, or job.
- FR-12. The engine, web UI, and all jobs run as processes inside this single container. Jobs are plain processes with no per-job sandbox; isolation means the container is isolated from the host.
- FR-13. The container user is `sandfab` with home `/home/sandfab`.
- FR-14. Exactly one writable *persistent, shared* mount exists: `/home/sandfab/work`. All pipeline state, logs, job directories, and cross-stage shared data live only there. Everything else on the container filesystem is read-only, with one exception: a container-local ephemeral scratch tmpfs MAY be mounted at `/tmp` (and `/run` if a tool requires it). This tmpfs is local to the container only — it is not a host mount, is not shared between pipelines in any durable way, and its contents do not survive the container. It exists for transient scratch use by tools that assume a writable `/tmp`; it is not a sanctioned location for pipeline outputs or cross-stage sharing. (User decision, 2026-12-01: `/tmp` writable is acceptable as long as it is local to the container only.)

### Artifacts and stage-to-stage sharing
- FR-15. Each job has a directory at `/home/sandfab/work/pipeline/<pipeline>/<stage>/<job>` that serves as both its working directory (cwd) and its output directory.
- FR-16. A job's cwd is its own directory. The engine does not auto-copy any files between jobs.
- FR-17. Jobs read earlier jobs' output by path across the shared `…/pipeline/<pipeline>/` tree; that tree is the shared state that carries information from one stage to the next.
- FR-18. Old trees accumulate. v1 performs no automatic cleanup; cleanup is manual only (except the clear-on-rerun behavior in FR-21).

### Concurrency and re-run
- FR-19. Many different pipelines may run concurrently.
- FR-20. The same pipeline cannot run twice at once: starting a pipeline whose run of the same name is already in progress is blocked.
- FR-21. Re-running a finished pipeline shows a warning stating the previous run of `<name>` will be cleared. On accept, the engine deletes the existing `/home/sandfab/work/pipeline/<name>/` tree and starts a fresh run. On cancel, nothing changes.
- FR-22. There is exactly one tree per pipeline name and no per-pipeline run history.

### Timeout and resume
- FR-23. Each pipeline run has a wall-clock timeout, defaulting to 60 minutes.
- FR-24. On timeout the pipeline enters TIMEDOUT: running job processes are sent `SIGSTOP` and their PTYs are kept alive; those jobs are marked TIMEDOUT.
- FR-25. Resume sends `SIGCONT` to the same processes and reattaches their terminals; the resumed jobs return to RUNNING and the pipeline continues.

### Terminal (interactive)
- FR-26. Every job is PTY-backed. Job output is always tee'd to a log file and simultaneously streamed to the browser.
- FR-27. Opening a running job shows scrollback plus a live tail plus a typeable cursor that accepts input.
- FR-28. Opening a finished job shows a replay of the stored log with no input accepted.
- FR-29. Each open job terminal is its own bidirectional WebSocket bound to that job's PTY. Terminal resize events are forwarded to the PTY.
- FR-30. A job blocked on input holds its stage until the input is provided.
- FR-31. The container is single-user; there is no arbitration over who may type.
- FR-32. WAIT detection ("blocked on stdin") is best-effort, derived from inspecting the job's process state on Linux via `/proc/<pid>`. It may occasionally mislabel RUNNING as WAIT or vice versa.

### Web UI (GitLab-CI-like)
- FR-33. The web UI is served by a process inside the container on a published port and is opened in the host browser.
- FR-34. The landing page lists pipelines by name with their status.
- FR-35. Clicking a pipeline shows a GitLab-style stage/job graph.
- FR-36. Clicking a job opens its terminal in a same-page tabbed panel under the graph. Several terminals can be live at once and are switched via tabs.

### States
- FR-37. Job states are: PENDING (not started), RUNNING, WAIT (running but blocked on terminal input, best-effort), SUCCESS, FAILED, SKIPPED (an upstream stage failed), TIMEDOUT (frozen by the pipeline timeout, resumable).
- FR-38. Pipeline states are: RUNNING, SUCCESS, FAILED, TIMEDOUT.
- FR-39. State transitions are reflected in the UI as they occur (PENDING → RUNNING → optionally WAIT → SUCCESS/FAILED, with SKIPPED/TIMEDOUT as described).

## Non-Functional Requirements

- NFR-1. Stack is locked: Python with FastAPI, server-rendered pages, WebSockets, and `xterm.js` for the browser terminal, with a Python PTY backend.
- NFR-2. The container must be long-lived and survive across pipeline runs; engine state for in-progress runs lives in-process for the lifetime of the container.
- NFR-3. Terminal output must stream to the browser with low enough latency to feel live during a running job (interactive use).
- NFR-4. Concurrent pipelines must not interfere with each other's working trees, PTYs, or state tracking.
- NFR-5. Because the only writable location is `/home/sandfab/work`, the engine must confine all writes (logs, job directories, any runtime state files) to that mount.

## Acceptance Criteria

1. Given a valid `pipeline.yml` with an ordered `stages:` list and jobs assigned to those stages, when it is loaded, the engine accepts it and displays the pipeline on the landing page by name with an initial status.
2. Given a `pipeline.yml` where a stage has 0 jobs or more than 5 jobs, when it is loaded, the engine rejects it with an error identifying the offending stage.
3. Given a `pipeline.yml` with a duplicate job name within one stage, or a duplicate stage name within the pipeline, when it is loaded, the engine rejects it with an error identifying the duplicate.
4. Given an attempt to create/run a pipeline whose name already exists globally, the engine does not create a second pipeline of that name (unique-name rule enforced).
5. Given a job that references a stage not present in `stages:`, when loaded, the engine rejects it with an error.
6. When a pipeline is run, all jobs in the first stage start in parallel and reach RUNNING, while jobs in later stages remain PENDING until their stage begins.
7. A stage's jobs begin only after every job in the preceding stage has reached SUCCESS.
8. A job whose script issues a non-zero exit transitions to FAILED, its stage is marked failed, and every job in every downstream stage is marked SKIPPED and never starts.
9. Each job runs `bash -e` over its script lines with its cwd set to `/home/sandfab/work/pipeline/<pipeline>/<stage>/<job>`, and the first failing command stops the job.
10. A job in a later stage can read a file written by a job in an earlier stage via the shared `…/pipeline/<pipeline>/` path, demonstrating stage-to-stage sharing with no engine auto-copy.
11. Clicking Run in the UI starts the pipeline; the documented CLI action starts the same pipeline equivalently.
12. Two different pipelines started close together both run concurrently to completion without interfering with each other.
13. Attempting to start a pipeline whose same-named run is already in progress is blocked, and the UI/CLI reports it is blocked.
14. Re-running a finished pipeline shows a warning naming the pipeline; on accept the existing `/home/sandfab/work/pipeline/<name>/` tree is deleted and a fresh run starts; on cancel the tree and status are unchanged.
15. Opening a running job's terminal shows prior output (scrollback), continues to tail live output, and accepts typed input that reaches the job's stdin.
16. Opening a finished job's terminal replays the stored log and accepts no input.
17. Multiple job terminals can be open simultaneously, each on its own bidirectional WebSocket bound to that job's PTY, switchable via tabs in the same page under the graph.
18. Resizing a terminal in the browser forwards the new dimensions to the corresponding PTY.
19. A job that blocks on stdin keeps its stage from completing until input is supplied, and the job is shown as WAIT (best-effort) while blocked.
20. Every job's output is present in a log file under the writable mount in addition to being streamed to the browser.
21. When a running pipeline exceeds its 60-minute wall-clock timeout, the pipeline becomes TIMEDOUT, its running jobs are marked TIMEDOUT, those processes are stopped with `SIGSTOP`, and their PTYs remain alive.
22. Resuming a TIMEDOUT pipeline sends `SIGCONT` to the stopped processes, reattaches their terminals, returns those jobs to RUNNING, and the pipeline continues toward completion.
23. The landing page lists all pipelines by name with current status; clicking one shows a GitLab-style stage/job graph; clicking a job opens its terminal in a same-page tabbed panel.
24. Job status values observed in the UI are limited to PENDING, RUNNING, WAIT, SUCCESS, FAILED, SKIPPED, TIMEDOUT; pipeline status values are limited to RUNNING, SUCCESS, FAILED, TIMEDOUT.
25. The container runs as user `sandfab` with home `/home/sandfab`. A job's writes to `/home/sandfab/work` persist and are shared across stages; writes anywhere else fail because the filesystem is read-only, except transient writes to the container-local ephemeral `/tmp` (and `/run`) tmpfs, which succeed but do not persist beyond the container and are not a sanctioned sharing location (see FR-14).
26. The full v1 demo path succeeds end to end: browser → pipeline list → Run → watch jobs move PENDING → RUNNING → (WAIT) → SUCCESS/FAILED with live interactive terminals in a same-page tabbed panel → a later stage consumes an earlier stage's output by path → final pipeline status shown.

## Out of Scope

- Any integration with real GitLab or any external CI service.
- Per-job sandboxing or any isolation stronger than the single container being isolated from the host.
- Spawning a container per pipeline, stage, or job.
- `allow_failure`, retries, manual-approval gates, or any job-control feature beyond those listed.
- Automatic cleanup or garbage collection of old pipeline trees (manual cleanup only, aside from clear-on-rerun).
- Per-pipeline run history or storing more than one tree per pipeline name.
- Multi-user access control, authentication, or arbitration over terminal input.
- Guaranteed-accurate WAIT detection; it is explicitly best-effort.
- Configurable timeouts beyond the stated 60-minute default (no per-pipeline override specified for v1).
- Secrets management, artifacts upload/download beyond the shared filesystem tree, caching, and scheduled/triggered-by-event pipelines.

## Assumptions

- A-1. "A re-run is blocked while a run of that name is in progress" (FR-20) means the engine refuses to start and reports the block; it does not queue the re-run. INTENT.md does not mention queuing, so no queue is assumed.
- A-2. The CLI action (FR-10) runs against the same engine process inside the container (e.g., invoked within the container or via the published API), rather than being a separate executor. INTENT.md states it is "an equivalent CLI action" without specifying transport.
- A-3. Pipeline definitions (`pipeline.yml`) are provided to the engine from within the container's readable filesystem or the writable mount; INTENT.md does not specify an upload mechanism, so a file-path/discovery approach is assumed and left for design.
- A-4. "Fully succeeds" for a stage (FR-6) means all jobs in the stage reached SUCCESS; a stage with any FAILED job is a failed stage.
- A-5. The TIMEDOUT timer is wall-clock from pipeline start and is not paused while a job is in WAIT; INTENT.md calls it a "wall-clock timeout" without exceptions.
- A-6. On the Run of a finished pipeline (FR-21), only the clear-on-accept deletes a tree; otherwise trees persist. The warning/accept/cancel flow applies only to re-running a finished pipeline, not to a first run or a blocked concurrent run.
- A-7. The published UI port and exact `pipeline.yml` schema details (field names beyond `stages`, `stage`, `script`) are left to the design phase; this document fixes only the behavior INTENT.md states.
