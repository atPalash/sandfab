# Sandfab

Sandfab runs staged shell pipelines in a rootless Podman container with
persistent AI-client logins and user-chosen tools.

## Language

**User Tool**:
An optional AI or forge client (Copilot CLI, Claude Code, Kiro CLI, `gh`,
`glab`) or **Skill Pack** (Caveman, Matt Pocock skills) installed by the
**First-Use Wizard** at the user's choice, instead of being baked into the
container image.
_Avoid_: baked-in tool, built-in CLI (for these tools)

**First-Use Wizard**:
The interactive terminal setup (`fuw.py`) that installs the **User Tools**
the user selects into persistent volumes, then logs each tool in. Rerunning
it adds missing tools, skips installed ones, and preserves user edits.
_Avoid_: login wizard, setup script

**Skill Pack**:
A client extension (Caveman, Matt Pocock skills) installed into a client's
home or plugin system. A **Skill Pack** exists only for a client the user
has installed.
_Avoid_: tool, plugin (except for Matt Pocock skills in Copilot, where
plugin is the client's own term)

**Persistent Login State**:
Credentials and configuration stored in the `sandfab-copilot`,
`sandfab-claude`, `sandfab-kiro`, and `sandfab-config` volumes. It survives
image rebuilds and `reset`, unlike tools baked into an image layer.
_Avoid_: session, auth cache

**Lighter Container**:
The container image without **User Tools**. Node.js remains in the base
image by explicit decision, so "lighter" does not mean tool-runtime-free.
_Avoid_: slim image (unqualified)
