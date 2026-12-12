# Sandfab AI resources

## Purpose

Sandfab packages AI resources for terminal jobs. The first resource is the
caveman integration, which Claude, Copilot, or Kiro loads and applies itself.
Sandfab does not execute skills or implement an AI client.

Caveman is not installed at image build time. The first-use wizard
(`fuw.py`) installs it, pinned by the `CAVEMAN_VERSION` constant in
`fuw.py` (`v5.1.0`), only for AI clients the user has installed
(Copilot, Claude, Kiro). Rerunning the wizard skips clients whose
Caveman files already exist, so user edits are never overwritten.

The installer manages full client integrations. Local files under
the image user's home remain available to the clients. The work volume remains
reserved for pipeline definitions, artifacts, logs, and run state.

## Client discovery

The Caveman installer writes the skill directory into each supported
client home it is run for (there is no entrypoint linking step):

```text
$HOME/.copilot/caveman (Copilot skills also land under $HOME/.agents/skills/caveman)
$HOME/.kiro/skills/caveman
$HOME/.claude/plugins/cache/caveman/caveman/<version>/skills/caveman (Claude plugin install)
```

The wizard recognises these locations (and the legacy
`$HOME/.claude/skills/caveman`) when deciding whether Caveman is already
installed for a client, so a rerun never overwrites user edits.

The installer owns client-specific skill paths and configuration. Client
specific MCP resources may use separate directories later.

## Pipeline use

Jobs remain ordinary terminal commands:

```yaml
script:
  - copilot -p "Use caveman skill to review this pipeline"
```

or:

```yaml
script:
  - kiro-cli chat --no-interactive "Use caveman skill to review this pipeline"
```

The `demo-ai` pipeline verifies both skill paths before starting its Copilot
and Kiro jobs.

## Scope

Sandfab packages and invokes terminal clients. Caveman installer owns skill,
agent, command, hook, and client integration files. Sandfab does not add MCP
handling, AI-specific pipeline syntax, or Sandfab-side skill execution.
