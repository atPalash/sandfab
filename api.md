| # | Method & Endpoint | Purpose |
| :- | :--- | :--- |
| 1 | `GET /api/pipelines` | List pipelines from `DEFINITIONS_ROOT` + KPI counts (`?q=&status=&sort=name&order=asc`), including stage & job statuses (`IDLE`, `RUNNING`, `TIMEDOUT`, `SUCCESS`, `FAILED`, `CANCELLED`) |
| 2 | `POST /api/pipelines` | Create pipeline (`name`, `stages`, `jobs` with `script` & optional `output`, `secrets`; validates safe names, 1–5 jobs/stage) |
| 3 | `GET /api/pipelines/{name}` | Get pipeline definition + current run `status` / `is_active` for Edit page |
| 4 | `PUT /api/pipelines/{name}` | Save edited pipeline definition (atomic replace; supports renaming when idle, returns `409` if active or name exists) |
| 5 | `POST /api/pipelines/{name}/duplicate` | Clone pipeline under optional `{ "name": "..." }` or auto-incremented `{name}-copy`, `{name}-copy-2`, … |
| 6 | `DELETE /api/pipelines/{name}` | Delete pipeline (block with `409` if `RUNNING`/`TIMEDOUT`) |
| 7 | `POST /api/pipelines/{name}/run` | Start / re-run (`{ "confirm": true }` to clear finished run; returns `409` with `needs_confirm: true` if unconfirmed finished run exists, or `409` blocked if `RUNNING`/`TIMEDOUT`) |
| 8 | `POST /api/pipelines/{name}/resume` | Resume a `TIMEDOUT` run (`SIGCONT`) |
| 9 | `POST /api/pipelines/{name}/cancel` | Cancel an active (`RUNNING`/`TIMEDOUT`) run |
| 10 | `GET /api/pipelines/{name}/stages/{stage}/jobs/{job}/logs` | Fetch `console.log` (ANSI-cleaned by default, `?q=` search, or `?raw=1` for raw xterm.js replay) |
| 11 | `WS /ws/pipelines/{name}/stages/{stage}/jobs/{job}/terminal` | Live PTY stream + stdin input (for `WAIT` jobs) + terminal resize |
| 12 | `GET /api/events` (SSE) | Push live pipeline/stage/job status changes (KPIs, stage dots, `WAIT` indicator, and Follow active job) |
| 13 | `GET /api/terminals` | List interactive container shell sessions |
| 14 | `POST /api/terminals` | Create and start a new interactive `bash -l` PTY session (optional `{ "name": "..." }`) |
| 15 | `PATCH /api/terminals/{id}` | Rename an interactive terminal tab |
| 16 | `POST /api/terminals/{id}/restart` | Restart an interactive terminal session in place |
| 17 | `DELETE /api/terminals/{id}` | Terminate and close an interactive terminal session |
| 18 | `WS /ws/terminals/{id}` | Interactive shell PTY stream (scrollback replay, stdin input, resize, clear; same-origin checked) |
