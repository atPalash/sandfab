# Implementation Plan — sandfab v1

Built from the approved design `02-design.md` (revision 4). The design-loop ended
`CHANGES_REQUESTED` with 5 open findings in `design-review.json`; each has a precise
prescribed fix, so this plan folds those fixes into the relevant items rather than leaving
gaps for the implementer. All new code lives in a new `sandfab/` package; patterns are
reused from the prior "factory" code at commit `406f206` (single FastAPI app, Pydantic
models, in-process registries, `asyncio.create_subprocess_exec`, `unittest`-style tests).

Decisions made here (design was silent; chosen so existing behavior holds and nothing new
errors):
- **Test framework:** stdlib `unittest` (matching `factory/tests/test_app.py` at `406f206`),
  run with `python3 -m pytest` which discovers `unittest.TestCase`/`IsolatedAsyncioTestCase`.
  `pytest` stays out of `requirements.txt` (it is only a dev runner, present on the host).
- **Path/timeout config via env:** `config.py` reads `SANDFAB_WORK_ROOT` (default
  `/home/sandfab/work`), `SANDFAB_TIMEOUT` (default 3600, design-sanctioned), and
  `SANDFAB_PORT` (default 8000). The env override of `WORK_ROOT` mirrors the prior
  `FACTORY_DATA_DIR` pattern and lets unit tests point every derived path at a tmpdir off the
  real mount. Everything else derives from `WORK_ROOT` exactly as the design requires.
- **`assert_contained`/`PathSafetyError` live in `config.py`** (next to `WORK_ROOT`), imported
  by both `pty_session.py` and `runner.py` — the design assigns ownership to those two
  modules but the single helper needs one home beside the constant it guards.
- **Finding 3 (make vs. slim Dockerfile):** keep the revision-4 slim Dockerfile
  (`python3`, `python3-venv`, `bash`, `ca-certificates`, `procps`) and make the acceptance-#26
  demo use only installed tools (shell builtins + `python3`): stage 1 writes a file under its
  job dir, stage 2 reads it by path. The `- make` line in the design's schema snippet is
  illustrative syntax only, not the demo. Dockerfile package list and demo stay in agreement.

Verification uses `python3 -m pytest` from the worktree root
`/home/z223050330/dev/sandfab`. Runtime deps are already installed for this user; if a fresh
environment is used, run `python3 -m pip install --user --break-system-packages -r
requirements.txt httpx` first (venv is unavailable: `ensurepip` is missing, PEP-668 external
management, so `--break-system-packages` is required). `pyyaml` is already present on the host.

---

- [ ] 1. Create the project foundation: `requirements.txt`, the package skeleton, and the
      pure-logic modules `config.py` (paths/constants from `WORK_ROOT`, `SANDFAB_TIMEOUT`,
      `SANDFAB_PORT`, plus `PathSafetyError` and `assert_contained`), `states.py` (`JobStatus`,
      `PipelineStatus` enums), `models.py` (`is_safe_name`, `PipelineDefError`,
      `DuplicateKeySafeLoader`, `JobDef`/`PipelineDef` Pydantic models, `load_pipeline_yaml`
      with every validation and cross-field rule from the design), and `registry.py`
      (definition registry with global-name uniqueness, `runs` dict, and the pure
      block/warn/clear re-run decision function). Add unit tests covering every `is_safe_name`
      rejection (`.`/`..`/`...`/`.hidden`/`-flag`/whitespace/`/`), 1–5 per-stage job-count
      bounds, missing-stage reference, duplicate `(stage,name)`, same name across stages,
      `DuplicateKeySafeLoader` duplicate-key rejection, `assert_contained` refusing a mismatched
      or non-strictly-contained target, and the re-run decision table.
      Files: `requirements.txt`, `sandfab/__init__.py`, `sandfab/config.py`, `sandfab/states.py`,
      `sandfab/models.py`, `sandfab/registry.py`, `tests/__init__.py`, `tests/test_models.py`,
      `tests/test_registry.py`
      Verify: `python3 -m pytest tests/test_models.py tests/test_registry.py -q` — all new tests pass.

- [ ] 2. Create `sandfab/pty_session.py`: `PtySession` owning one job's PTY and process —
      `pty.openpty`, write `script.sh`, spawn `bash -e` via `asyncio.create_subprocess_exec`
      with `start_new_session=True` and a `_make_controlling_tty` preexec that only calls
      `TIOCSCTTY` (never `setsid`), non-blocking master, `_reap`/`_exited`-Event re-awaitable
      `wait()`, the `add_reader` read loop teeing to `console.log` and fanning out to bounded
      subscriber queues (`QUEUE_MAX_CHUNKS=2000`, `QUEUE_MAX_BYTES=16MiB`, drop+close 4408 on
      overflow), `write`, `resize` (1–1000 bounds), `stop`/`cont`/`kill` via `killpg` wrapping
      `ProcessLookupError`, and the `/proc`-based wait-detection parser using
      `state = line.rpartition(")")[2].split()[0]` (finding 3). Add unit tests for the parser
      (including a `comm` with spaces and `)`) and the backpressure drop logic, plus
      integration tests spawning real `bash -e` (wait() returns real exit code, backgrounded
      grandchild does not hang wait(), console.log matches output, TIOCSWINSZ takes effect).
      Depends on item 1 (`config.assert_contained`, `config` paths).
      Files: `sandfab/pty_session.py`, `tests/test_pty_session.py`
      Verify: `python3 -m pytest tests/test_pty_session.py -q` — unit and integration tests pass.

- [ ] 3. Create `sandfab/runner.py`: `JobState` (with `started: asyncio.Event`), `StageState`,
      `RunState` dataclasses; `start_stage` (idempotent — spawns only `pty is None` jobs, sets
      `started`), `await_stage` (gather `run_job` over non-terminal jobs only), `run_job`,
      `execute_run(run, start_index, resume_in_flight)` with skip propagation, the timeout
      `timer` task (`SIGSTOP` frozen jobs, cancel task, cancel timer in `finally`), `resume`
      (`SIGCONT`, fresh budget), per-run data/control tree creation through `assert_contained`,
      the re-run tree clear calling `close()` on live PTYs, and the ~1s wait-detection poll.
      Fold in findings: set `run.status = FAILED`/`SUCCESS` after the stage loop guarded on
      `status == RUNNING` (finding 2); call `job.started.set()` on skip and in the clear/teardown
      path for every still-`PENDING` `pty is None` job (finding 1); the poll scans only
      `RUNNING`/`WAIT` jobs, sets `WAIT`/reverts to `RUNNING`, never touches
      `PENDING`/`TIMEDOUT`/terminal (finding 4). Add `tests/test_runner.py`: unit tests with
      `PtySession` mocked (sequencing, skip propagation, idempotent `start_stage` on a mixed
      resume, terminal-status assignment, timer cancellation on normal completion, started-set
      on skip) and integration tests (two-stage pipeline with cross-stage file read; timeout →
      SIGSTOP+cancel with PTYs open and wait() pending, then resume → SIGCONT with the same
      process finishing and a prior-SUCCESS job not re-running).
      Depends on items 1 and 2.
      Files: `sandfab/runner.py`, `tests/test_runner.py`
      Verify: `python3 -m pytest tests/test_runner.py -q` — all tests pass.

- [ ] 4. Create the web/CLI layer: `sandfab/app.py` (FastAPI app; startup + reload scan of
      `WORK_ROOT/definitions/*.yml`; JSON API `GET /api/pipelines/{name}`,
      `POST .../run?confirm=`, `.../resume`, `GET /api/definitions/reload`; page routes
      `GET /`, `GET /pipelines/{name}`; the `GET /ws/jobs/{pipeline}/{stage}/{job}` WebSocket
      with the full branch logic — `no_job`/4404, `pty is None` split into SKIPPED/4405 and
      PENDING awaiting `job.started`, the atomic capture-N-then-register replay-to-live handoff,
      read-only replay for finished jobs, TIMEDOUT register-but-no-input, 4408 on overflow),
      the Jinja2 templates and static assets (`templates/index.html`, `templates/pipeline.html`,
      `static/app.css`, `static/app.js`, vendored `static/vendor/xterm.js|xterm.css|
      xterm-addon-fit.js`), and `sandfab/cli.py` (thin HTTP client: `run`/`list`/`resume`). Fold
      in finding 5: the PENDING fall-through runs the same atomic capture-N stretch, not a
      hardcoded `N=0`. Add `tests/test_app.py` using Starlette `TestClient` for the run decision
      table (409 already-running, 409 warn-no-confirm, confirm clears+starts), reload, and the
      WebSocket branches (4404 unknown job, 4405 skipped, atomic replay-then-live, read-only
      finished).
      Depends on items 1–3. Vendoring xterm needs one-time network access to a pinned CDN/npm
      tarball; files are committed so the offline container serves them.
      Files: `sandfab/app.py`, `sandfab/cli.py`, `sandfab/templates/index.html`,
      `sandfab/templates/pipeline.html`, `sandfab/static/app.css`, `sandfab/static/app.js`,
      `sandfab/static/vendor/xterm.js`, `sandfab/static/vendor/xterm.css`,
      `sandfab/static/vendor/xterm-addon-fit.js`, `tests/test_app.py`
      Verify: `python3 -m pytest tests/test_app.py -q` passes; `python3 -c "import sandfab.app"`
      imports cleanly.

- [ ] 5. Create the container and launcher: `Dockerfile` (`ubuntu:22.04`; install `python3`,
      `python3-venv`, `bash`, `ca-certificates`, `procps`; uid/gid 1000 `sandfab`;
      `/opt/venv` with `pip install -r requirements.txt`; `COPY sandfab/ /opt/sandfab/`;
      `USER sandfab`; `CMD` runs Uvicorn on 8000) and `sandfab.sh` (single-writable-mount
      launcher: `--read-only`, `--tmpfs /tmp` + `/run`, `-v sandfab-work:/home/sandfab/work`,
      single free-port `[SANDFAB_PORT,9000)` published as `P:8000`, `-e HOME=/home/sandfab/work`,
      `-e PYTHONDONTWRITEBYTECODE=1`, no password, no `ttyd`, no `/host`). Add an example demo
      definition `examples/demo.yml` using only shell builtins + `python3` (stage 1 writes a
      file into its job dir, stage 2 reads it by path) so acceptance #26 runs on the slim image.
      Files: `Dockerfile`, `sandfab.sh`, `examples/demo.yml`
      Verify: `bash -n sandfab.sh` reports no syntax error; `python3 -c "import yaml,sys;
      yaml.safe_load(open('examples/demo.yml'))"` loads; `podman build -t sandfab:latest .`
      succeeds (needs network for apt/pip; if unavailable, record the command in findings for a
      networked run).

## Digest

Greenfield: no files or tests exist today, so no tests pass at baseline. Build/verify is
`python3 -m pytest tests/ -q` from `/home/z223050330/dev/sandfab`. Host verified: Python
3.13.5, pytest 9.2.0, `pyyaml` 6.0.4 present; `pydantic`/`fastapi`/`uvicorn`/`jinja2`/`httpx`
installed for this user via `pip install --user --break-system-packages`; `podman` on PATH;
venv unavailable (ensurepip missing). Prior factory source read at commit `406f206`
(`sandfab.sh`, `Dockerfile`, `factory/app.py`, `factory/tests/test_app.py`,
`factory/requirements.txt`).

- `requirements.txt` — `fastapi`, `uvicorn[standard]`, `jinja2`, `pyyaml`, `pydantic`.
  Covered by: every test (install source). Verify: imports succeed.
- `sandfab/config.py` — `WORK_ROOT`/`PIPELINE_ROOT`/`CONTROL_ROOT`/`DEFINITIONS_ROOT` from
  `SANDFAB_WORK_ROOT`; `TIMEOUT_SECONDS` from `SANDFAB_TIMEOUT`; `PORT`; `class PathSafetyError`;
  `def assert_contained(candidate: Path, expected: Path) -> Path`. Covered by:
  `tests/test_models.py` (assert_contained). Verify: item 1 command.
- `sandfab/states.py` — `class JobStatus(Enum)` = PENDING/RUNNING/WAIT/SUCCESS/FAILED/SKIPPED/
  TIMEDOUT; `class PipelineStatus(Enum)` = RUNNING/SUCCESS/FAILED/TIMEDOUT. Covered by:
  `tests/test_runner.py`, `tests/test_models.py`. Verify: item 1 command.
- `sandfab/models.py` — `_NAME_RE`, `def is_safe_name(s)->bool`, `class PipelineDefError`,
  `class DuplicateKeySafeLoader(yaml.SafeLoader)`, `class JobDef(BaseModel)`,
  `class PipelineDef(BaseModel)`, `def load_pipeline_yaml(path)->PipelineDef`. Covered by:
  `tests/test_models.py`. Verify: item 1 command.
- `sandfab/registry.py` — definition dict + `runs: dict[str, RunState]`;
  `def register_definition(...)` (global-name uniqueness); re-run decision function returning
  block / warn / clear / start. Covered by: `tests/test_registry.py`. Verify: item 1 command.
- `sandfab/pty_session.py` — `class PtySession` with `__init__`, async spawn,
  `_make_controlling_tty`, `_reap`, `async def wait()->int`, `_on_readable`, subscriber
  register/drop, `write`, `resize`, `stop`/`cont`/`kill`, `is_waiting_on_input` + `/proc`
  parser (`rpartition(")")`). Covered by: `tests/test_pty_session.py`. Verify: item 2 command.
- `sandfab/runner.py` — `@dataclass JobState/StageState/RunState`; `def start_stage`,
  `async def await_stage`, `async def run_job`, `async def execute_run(run,start_index=0,
  resume_in_flight=False)`, timeout timer callback, `async def resume(name)`, wait poll.
  Folds findings 1/2/4. Covered by: `tests/test_runner.py`. Verify: item 3 command.
- `sandfab/app.py` — FastAPI `app`, startup/reload scan, `GET /api/pipelines/{name}`,
  `POST /api/pipelines/{name}/run`, `POST /api/pipelines/{name}/resume`,
  `GET /api/definitions/reload`, `GET /`, `GET /pipelines/{name}`,
  `WebSocket /ws/jobs/{pipeline}/{stage}/{job}` (folds finding 5). Covered by:
  `tests/test_app.py`. Verify: item 4 command.
- `sandfab/cli.py` — `main()` dispatch `run`/`list`/`resume` over `http://127.0.0.1:8000`.
  Covered by: smoke import in `tests/test_app.py`. Verify: `python3 -m sandfab.cli --help`.
- `sandfab/templates/*.html`, `sandfab/static/*` (incl. vendored xterm) — served by `app.py`;
  verified by `tests/test_app.py` route checks. Verify: item 4 command.
- `Dockerfile`, `sandfab.sh`, `examples/demo.yml` — Covered by: `bash -n`, YAML load, and
  `podman build`. Verify: item 5 commands.
