# Sandfab

Sandfab runs staged shell pipelines in a rootless Podman container. The local web dashboard is the primary way to create, run, schedule, and inspect pipelines.

## First use

1. Build and start Sandfab:

```bash
./sandfab.sh build
./sandfab.sh up
```

2. Open the dashboard at `http://localhost:8000`:

```bash
./sandfab.sh view
```

3. In **Pipelines**, create a pipeline. Add stages from top to bottom, then add jobs and their shell scripts to each stage.

4. Set **Run timeout (minutes)**. Leave scheduling disabled for a manual pipeline, or enter a UTC cron expression and enable it.

5. Save the pipeline and select **Run**. Open a job terminal to watch output, inspect stage/job statuses, and rerun a failed stage when needed.

6. Use **Terminals** for interactive container shells and **Analytics** for pipeline history.

Add an existing YAML definition to the persistent work volume when needed:

```bash
./sandfab.sh add pipeline.yml
```

Stop the container with `./sandfab.sh down`. Use `./sandfab.sh reset` to also delete all stored definitions, runs, and outputs.

After starting the container, open the dashboard's **Terminals** view and run
the guided setup wizard:

```bash
fuw.py
```

## Tool setup

User tools (Copilot CLI, Claude Code, Kiro CLI, `gh`, `glab`, the Caveman
and Matt Pocock skill packs) are not baked into the image. Run the wizard
in the dashboard's **Terminals** view and answer `y` only for the tools you
need: it installs each selected tool user-locally into `~/.local` (the
persistent `sandfab-tools` volume, no `sudo`), then runs its login prompt.
Skill packs install only for clients you have installed. For Copilot, the
wizard uses the OAuth device-code flow, which works inside the container
without a localhost browser callback:

```bash
fuw.py
```

Press Enter to skip any tool. For Copilot, enter the one-time code shown in
the terminal at `https://github.com/login/device`. Close the terminal when
finished. Copilot, Kiro, Claude, GitLab, and GitHub credentials are stored
in persistent named volumes, so container restarts and image rebuilds do
not require login again. `reset` removes pipeline data but keeps both the
credentials and the installed tools (`sandfab-tools`); delete that volume
manually (`podman volume rm sandfab-tools`) to wipe tools.

Rerunning the wizard adds missing tools, skips installed ones, and never
overwrites your edits to installed skill/config files. An existing
deployment upgrading to an image built without baked-in tools: after a
rebuild, rerun `fuw.py` to reinstall the tools you need — logins in the
`.copilot`/`.claude`/`.kiro`/`.config` volumes survive.

The wizard runs the corresponding login commands interactively. If a
troubleshooting or provider-specific flow requires it, commands can also be
run manually in the terminal. A job that needs a tool you have not
installed fails with that tool's name; install it by rerunning `fuw.py`.

Git jobs use HTTPS. Keep environment values and tokens in the persistent `.config` environment file, then source that file from the dashboard terminal before running a pipeline. Do not put tokens in pipeline YAML or scripts.

**Git completion:** Interactive login shells in the container (dashboard Terminals and `./sandfab.sh shell`) complete `git` automatically — subcommands, options, branches, tags, remotes, and paths. Type `git che` and press Tab to get `git checkout`. No setup is needed, the shell prompt is unchanged, and if the completion file shipped with `git` is ever missing, shell startup simply skips it silently.

## Optional PCS Engineering resources

To install skills and agents from a local `pcs-ai-engineering` checkout, copy
it into the persistent Sandfab work volume:

```bash
./sandfab.sh add /path/to/pcs-ai-engineering pcs-ai-engineering
```

In the dashboard's **Terminals** view, run:

```bash
cd /home/sandfab/work/pcs-ai-engineering
bash ./scripts/assemble-copilot.sh --product-line premium-monitoring
```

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
`console.log` and `result.md` files are not redacted. `--from-stage` reuses
earlier results only if every earlier job succeeded; reused jobs are marked
`reused`. See [`intents/handoff.md`](intents/handoff.md) and
[`examples/demo-handoff.yml`](examples/demo-handoff.yml).

Pipelines written for the previous handoff must be updated: the `output:` key
is rejected, and `$CONTEXT`, `$CONTEXT_DIR`, `$CONTEXT_RAW` and `$PREV` are no
longer set.

## Optional CLI

The CLI is useful for scripts and terminal-only runs:

```bash
./sandfab.sh list
./sandfab.sh demo run
./sandfab.sh demo status
./sandfab.sh demo attach
./sandfab.sh demo cancel
```

## Storage and configuration

The named `sandfab-work` volume stores definitions, pipeline output, run status, and logs. AI and GitLab configuration use persistent named volumes. Useful environment variables include:

- `SANDFAB_PORT` - dashboard port, default `8000`
- `SANDFAB_TIMEOUT` - default run timeout in seconds, default `3600`
- `SANDFAB_IMAGE` - image tag used by `sandfab.sh`

For Podman Compose, use `podman compose up -d --build` and `podman compose exec -it sandfab sandfab demo run`.
