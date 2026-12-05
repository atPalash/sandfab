# Sandfab AI resources

## Purpose

Sandfab packages AI resources for terminal jobs. The first resource is the
caveman integration, which Claude, Copilot, or Kiro loads and applies itself.
Sandfab does not execute skills or implement an AI client.

The image also runs pinned Caveman installation during build:

```text
CAVEMAN_VERSION=v5.1.0
```

The installer manages full client integrations. Local files under
the image user's home remain available to the clients. The work volume remains
reserved for pipeline definitions, artifacts, logs, and run state.

## Client discovery

The container entrypoint links the shared skill directory into each supported
client home:

```text
$HOME/.copilot/caveman
$HOME/.kiro/skills/caveman
$HOME/.claude/skills/caveman
```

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
