# sandfab — Web Dashboard Intent

Requirement: provide a browser-based dashboard for managing, running, and
inspecting pipelines inside the sandfab container, without weakening the
host-isolation boundary of `terminal.md` §4. This supersedes the "no web server"
deferral in `terminal.md` while keeping all CLI workflows intact.

## 1. Scope

- The container runs a FastAPI/Uvicorn web server (`python3 -m sandfab.web`) as
  its default entrypoint on port `8000` (configurable via `SANDFAB_PORT`).
- All CLI commands (`./sandfab.sh <name> run`, `list`, `shell`, etc.) continue
  to work via `podman exec` against the same container and work volume.
- Single-page frontend served from `sandfab/static/` with vendored `xterm.js`
  and `addon-fit` (no external CDN dependencies at run time).

## 2. Security & network boundary

- The dashboard executes pipeline scripts and exposes interactive WebSocket
  PTYs with **no built-in authentication**.
- Both `compose.yaml` and `sandfab.sh` publish the port strictly to **loopback**
  (`127.0.0.1:${SANDFAB_PORT:-8000}:8000`) so it is not reachable from the LAN.
- Credentials and tokens are **not** managed in the web UI (the editor omits a
  Secrets field; users authenticate forge and AI CLIs manually from
  `./sandfab.sh shell` as described in `forge.md`).
- No host bind mounts are added; rootless Podman + `--userns=keep-id` remains
  the host boundary.

## 3. Dashboard & pipeline lifecycle

- **Pipeline list & KPIs (`GET /api/pipelines`, `GET /api/events` SSE):**
  shows Total / Running / Paused / Failed counts, search/status filtering,
  sorting, per-stage status dots, and `WAIT` (waiting for input) indicators,
  updated live over Server-Sent Events.
- **Lifecycle actions:** Run / Retry (with `409` confirmation guard before
  clearing a finished run), Resume (`TIMEDOUT` → `SIGCONT`), Cancel, Duplicate,
  and Delete (blocked with `409` while active).
- **Pipeline editor (`/pipelines/new`, `/pipelines/{name}/edit`):**
  create or edit pipeline definitions (`stages`, 1–5 `jobs` per stage, `script`,
  optional `inputs:`) with atomic YAML writes under `DEFINITIONS_ROOT`.
  - Pipeline names are editable on the Edit page when idle; `PUT /api/pipelines/{name}`
    renames the definition and cleans up prior run/status state, returning `409`
    if the pipeline is active or the target name already exists.

## 4. Job terminal (live & historical)

- **Live jobs (`RUNNING`, `WAIT`, `TIMEDOUT`, `PENDING`):** attach over
  `WS /ws/pipelines/{name}/stages/{stage}/jobs/{job}/terminal` to an interactive
  `xterm.js` terminal with stdin forwarding, terminal resize, copy, and
  auto-scroll. Mouse-tracking enable sequences are stripped so drag-selection
  works cleanly in TUI apps.
- **Completed jobs:** fetch raw `console.log` via
  `GET /api/pipelines/{name}/stages/{stage}/jobs/{job}/logs?raw=1` and replay
  it in a **read-only `xterm.js`** viewport so full-screen TUI sessions render
  accurately.
- **Log search:** when a query (`?q=...`) is entered in `Search logs...`, the
  backend strips ANSI/VT escape sequences via `context.clean_terminal` and
  returns matching plain-text lines in a `<pre>` view.

## 5. Limits and residual risk

- The dashboard is unauthenticated; do not bind it beyond `127.0.0.1` without
  adding authentication first.
- All endpoints are summarized in `api.md`.
