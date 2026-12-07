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

## Tool setup

Open the dashboard's **Terminals** view, create a container terminal, and run the logins there so credentials are available to pipeline jobs:

```bash
# GitHub Copilot
copilot login

# Kiro
kiro-cli login

# Claude Code: start the client, then choose /login
claude

# GitLab (use the company host and HTTPS)
glab auth login --hostname gitlab.apps.ge-healthcare.net --git-protocol https --token <GITLAB_TOKEN>
glab auth status
git config --global credential.https://gitlab.apps.ge-healthcare.net.helper '!glab auth git-credential'
# GitHub CLI, if needed by a pipeline
gh auth login
```

Close the terminal when finished. Copilot, Kiro, Claude, GitLab, and GitHub credentials are stored in persistent named volumes, so container restarts and image rebuilds do not require login again. `reset` removes pipeline data but does not remove these tool credentials.

Git jobs use HTTPS. Keep environment values and tokens in the persistent `.config` environment file, then source that file from the dashboard terminal before running a pipeline. Do not put tokens in pipeline YAML or scripts.

## Scheduled GitLab issue workflow

The bundled [`examples/dri-issues-check.yml`](examples/dri-issues-check.yml) is a template for an issue-driven scheduled job. It:

1. Fetches the first open GitLab issue, optionally filtered by `ISSUE_LABEL`.
2. Clones the target repository and asks Claude Code to implement the issue.
3. Runs checks and `git diff --check`.
4. Commits the changes, pushes an HTTPS branch, and creates a GitLab merge request with `glab`.

Before enabling its schedule, create the persistent environment file from the dashboard's **Terminals** view. For example:

```bash
mkdir -p ~/.config/sandfab
cat > ~/.config/sandfab/env <<'EOF'
GITLAB_PROJECT=group/project
GITLAB_REPO_URL=https://gitlab.apps.ge-healthcare.net/group/project.git
GITLAB_TARGET_BRANCH=main
ISSUE_LABEL=ai-ready
EOF
```

Authenticate `glab`, copy the example into the pipeline definitions, review the AI command and repository settings, then enable the cron schedule in the web editor. The schedule is disabled by default; the template runs at 09:00 UTC on weekdays when enabled.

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
    script:
      - echo test
```

Jobs in a stage run in parallel. Stages run in order. A failed stage skips later stages. The web editor displays the run timeout in minutes; YAML and API values are seconds.

### Stage handoffs

Later stages receive a compact, structured JSON handoff at `$CONTEXT`. It
contains prior job statuses, declared output names, references to detailed
per-job context files, and bounded redacted previews. Use
`$CONTEXT_DIR/<stage>/<job>.log` or declared `output:` files when more detail
is needed. The redacted full aggregate is available as `$CONTEXT_RAW` for
debugging and legacy commands; it is not the default AI prompt.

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
