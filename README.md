# Sandfab

Sandfab runs staged shell pipelines in a rootless Podman container. The local web dashboard is the primary way to create, run, schedule, and inspect pipelines.

The dashboard has no built-in authentication. Anyone with access can run
scripts and open shells. Keep the published port on `127.0.0.1`. Sandfab uses
rootless Podman with `keep-id` and named volumes. Jobs share one writable
container and can use each other's files and saved logins. Run only trusted
pipelines and keep credentials out of terminal output.

## First use

1. From the repository root, build and start Sandfab with rootless Podman Compose.

```bash
podman compose up -d --build
```

2. Open [the dashboard](http://localhost:8000).

3. In **Pipelines**, create a pipeline. Add stages from top to bottom, then add jobs and their shell scripts to each stage.

4. Set **Run timeout (minutes)**. Leave scheduling disabled for a manual pipeline, or enter a UTC cron expression and enable it.

5. Save the pipeline and select **Run**. Open a job terminal to watch output, inspect stage/job statuses, and rerun a failed stage when needed.

6. Use **Terminals** for interactive container shells and **Analytics** to open the placeholder for future reporting.

To import a local `pipeline.yml` named `pipeline`, run this from the host.
It replaces any existing definition at that path.

```bash
podman compose exec -T sandfab bash -c 'mkdir -p ~/work/definitions && cat > ~/work/definitions/pipeline.yml' < pipeline.yml
```

Use `podman compose down` to stop Sandfab and keep your data. Avoid
`down -v` unless you intend to delete **both pipeline data and tool logins**.
For a pipeline-only reset, stop Sandfab first, then remove only the
`sandfab-work` volume with `podman volume rm sandfab-work`. This also
deletes repositories and other files under `~/work`.

## Tool setup

Run `fuw.py` in the dashboard's **Terminals** view, or start it from the host
with `podman compose exec sandfab fuw.py`. The base image provides Git, Node.js
and npm. The wizard downloads selected clients as the Sandfab user. It skips
installed commands and offers skills and login separately. Press Enter to
skip any prompt. Rerun the wizard to add clients or retry failed steps.

| Client | Command |
| --- | --- |
| OpenAI Codex | `codex` |
| GitHub Copilot | `copilot` |
| Claude Code | `claude` |
| Kiro | `kiro-cli` |
| GitLab | `glab` |
| GitHub | `gh` |

For installation without login prompts, pass the desired commands in one
invocation. For example, to install Codex and GitHub CLI from the host, run

```bash
podman compose exec sandfab fuw.py --install codex gh
```

Run `issue.py --help` in the same terminal for the GitHub issue and pull request commands.

Codex uses [device authentication](https://developers.openai.com/codex/auth/).
Use the wizard's login prompt or run `codex login --device-auth` inside the
container. Follow the URL and one-time code displayed in the terminal.
Copilot also uses a device code. GitLab login defaults to
`gitlab.apps.ge-healthcare.net` and passes the token through standard input.
Keep tokens out of pipeline definitions and job logs.

The optional Caveman bundle adds skills and hooks to installed AI clients.
In noninteractive mode, `--caveman` limits installation to the AI clients
listed after `--install`. During testing the installer reported a critical
[Snyk alert for caveman-stats](https://skills.sh/JuliusBrussee/caveman/caveman-stats/security/snyk).
Review the bundle before enabling it. For Codex, review the hook in
`/hooks` before trusting it. The [AI example](examples/demo-ai.yml) uses
Caveman, Copilot, Claude and Kiro.

Compose preserves installed binaries in `sandfab-local`, shared skills in
`sandfab-agents`, and Codex settings in `sandfab-codex`. Existing client and
forge configuration volumes retain their names. After upgrading from a
previous image, run the wizard to install clients that used to ship with
the image. The GitHub and GitLab downloads target Linux amd64.

Clone HTTPS repositories under `~/work/repos` to keep them across rebuilds.
Git can use stored `glab` and `gh` logins. Jobs editing the same checkout in
parallel can overwrite each other's changes.

**Git completion:** Interactive login shells in the container (dashboard Terminals and `podman compose exec sandfab bash -l`) complete `git` automatically — subcommands, options, branches, tags, remotes, and paths. Type `git che` and press Tab to get `git checkout`. No setup is needed, the shell prompt is unchanged, and if the completion file shipped with `git` is ever missing, shell startup simply skips it silently.

## Optional PCS Engineering resources

To install skills and agents from a local `pcs-ai-engineering` checkout, copy
it into the persistent Sandfab work volume:

```bash
tar -C /path/to -cf - pcs-ai-engineering | podman compose exec -T sandfab tar -C /home/sandfab/work -xf -
```

Run `fuw.py` with Copilot installed and accept the prompt to run the
checkout's `scripts/assemble-copilot.sh` for `premium-monitoring`.
Only use a checkout you trust.

This installs the shared PCS-wide resources and the Premium Monitoring
Copilot skills and agents. MCP servers are not installed by this script.

## Pipeline definition

Definitions are YAML files with ordered stages and jobs:

```yaml
name: demo
stages: [build, test]
timeout: 3600 # seconds; defaults to SANDFAB_TIMEOUT or 3600
schedule:
  cron: "0 9 * * *" # UTC
  enabled: false
jobs:
  - name: compile
    stage: build
    script:
      - echo build
  - name: check
    stage: test
    script: |
      echo "checking:"
      cat "$INPUT_FILE"
```

`script:` is a list of lines, or a single string / `|` block. Jobs in a stage run in parallel. Stages run in order. A failed stage skips later stages. The web editor displays the run timeout in minutes; YAML and API values are seconds.

Each job runs in its own terminal. Open a job marked `WAIT` to answer a
prompt. Sandfab detects waiting jobs on a best-effort basis. A timeout
terminates active jobs. **Resume** restarts timed-out jobs, so scripts may
repeat side effects. **Cancel** ends the run. Completed terminals replay the raw log in read-only mode.

### Stage handoffs

Every job is a plain terminal job; input and output are automatic.

- **Inputs:** by default a job receives the results of every job in the
  previous stage. Pick others with `inputs: [stage/job, ...]` (always
  `stage/job`, from earlier stages only), or `inputs: []` for none.
- **Before a job starts**, its directory gets redacted copies of its inputs in
  `inputs/<stage>/<job>.md` and an `AGENTS.md` brief listing them and asking
  AI clients to write their final answer to `result.md`.
- **Result:** every job ends with `result.md` — the one the job (or its AI
  client) wrote, otherwise the job's cleaned terminal output. Full-screen
  programs that wrote no `result.md` get a warning. Open a job in the
  dashboard and choose **Show result** to see it.
- **Variables:** `$RESULT` (path of `result.md`), `$INPUTS_DIR`, `$INPUT_FILE`
  (all inputs combined, with `## Input: stage/job` headings), and
  `$SANDFAB_JOB_DIR`.

```yaml
  - name: review
    stage: verify
    script: claude -p "Review this patch for bugs." < "$INPUT_FILE"
  - name: chat
    stage: verify
    inputs: [implement/code]
    script: copilot -i --add-dir ~/work/repos/app "Discuss the patch in your inputs."
```

Run AI clients in the job directory (the default): that is where they find
`AGENTS.md` and may read `inputs/` and write `result.md`. To give them a
repository, add it with `--add-dir <dir>` instead of `cd` (for Claude, put `--`
before the prompt: `claude -p --add-dir <dir> -- "..."`). Shell steps can still
`cd`. Redaction
applies to the copies passed on and to the dashboard Result view; raw
`console.log` and `result.md` files are not redacted. Rerunning from a stage reuses
earlier results only if every earlier job succeeded; reused jobs are marked
`reused`. See [the handoff example](examples/demo-handoff.yml).

Before each job starts, Sandfab removes its previous result, inputs and
brief. Save any results you need before rerunning a pipeline, including
scheduled runs. Failed and cancelled jobs also produce results for debugging.

Pipelines written for the previous handoff must be updated: the `output:` key
is rejected, and `$CONTEXT`, `$CONTEXT_DIR`, `$CONTEXT_RAW` and `$PREV` are no
longer set.

## Automation

Open [the REST API documentation](http://localhost:8000/docs) for request
schemas. To import the bundled demo, follow the YAML import instructions
above using `examples/demo.yml` as the source and `demo.yml` as the destination.
Then run these commands on the host.

```bash
api="http://127.0.0.1:${SANDFAB_PORT:-8000}/api/pipelines"
curl -fsS "$api"
curl -fsS -X POST "$api/demo/run"
curl -fsS "$api/demo"
```

Starting a run returns immediately. Check its status before consuming results.
To cancel an active run, use `curl -fsS -X POST "$api/demo/cancel"`.
When the run endpoint requests confirmation, send `{"confirm":true}` as JSON
only if you intend to clear previous outputs. Add `"from_stage":"test"` to
the request to reuse successful stages before `test`.

## Storage and configuration

The named `sandfab-work` volume stores definitions, pipeline output, run status, and logs. AI and GitLab configuration use persistent named volumes. Useful environment variables include:

- `SANDFAB_PORT` - dashboard port, default `8000`
- `SANDFAB_TIMEOUT` - default run timeout in seconds, default `3600`
- `SANDFAB_IMAGE` - Compose image tag, default `sandfab:latest`
- `SANDFAB_CA_DIR` - build-time directory of `*.crt` CA certs to trust in the image (corporate TLS proxy), default `/usr/local/share/ca-certificates`

To use a prebuilt image, set `SANDFAB_IMAGE` and run `podman compose up -d --no-build`.

`podman compose` needs `podman-compose` (or `docker-compose`) on `PATH`. If it is missing and you have no root (PEP 668 distros included):

```bash
python3 -m pip install --target ~/.local/share/podman-compose/lib podman-compose
mkdir -p ~/.local/bin
printf '#!/bin/sh\nPYTHONPATH="$HOME/.local/share/podman-compose/lib" exec python3 -m podman_compose "$@"\n' > ~/.local/bin/podman-compose
chmod +x ~/.local/bin/podman-compose
```

## Architecture

Sandfab runs one Python process per workspace. Start it with the Compose
instructions above. The image invokes `python3 -m sandfab.main`. Keep one
server worker because it owns the scheduler, live job processes and terminal
connections.

| Directory under `sandfab/` | Responsibility |
| --- | --- |
| `engine/` | Pipeline lifecycle, UTC scheduling, stage execution and job handoffs |
| `storage/` | YAML definitions, latest run snapshots, schedule counters and workspace cleanup |
| `terminal/` | Job PTYs and interactive shell sessions |
| `web/` | FastAPI routes, dashboard snapshots, server-sent events and WebSocket I/O |
| `static/` | Browser modules for navigation, pipelines, editing, terminals and analytics |

Manual starts and scheduled starts both go through `engine/pipelines.py`.
Each status change saves the affected run and notifies dashboard subscribers.
After an unexpected shutdown, a saved active run appears as `ORPHANED`.
A manual rerun requires confirmation before replacing previous output.

### Reruns and recovery

During startup of a rerun, Sandfab temporarily moves the affected output
and logs aside on the same work volume. If preparing the run fails, it
restores the previous files and schedule counter. Once the new run starts,
its results replace those files even when a job fails. This rollback handles
startup exceptions. A hard shutdown during the swap can leave a hidden
`.start-*` directory in the work volume.

The latest run snapshot includes job exit codes, warnings and errors.
Older snapshots remain readable, though details that were never saved
cannot be reconstructed. A cron expression must have a reachable next
occurrence. A failed scheduled start is logged and other pipelines continue.

## Testing

In a Python virtual environment with Node.js and rootless Podman available,
run the full suite from the repository root.

```bash
python -m pip install -r requirements.txt httpx playwright
python -m playwright install chromium
podman build -t localhost/sandfab:test .
SANDFAB_BROWSER_TEST=1 SANDFAB_CONTAINER_TEST=1 SANDFAB_TEST_IMAGE=localhost/sandfab:test python -m unittest discover
node --test tests/rail-scroll.test.mjs
```

The browser tests use Chromium and a temporary workspace. The container
tests use disposable containers. Run `python -m unittest discover` without
the flags to skip those two groups.
