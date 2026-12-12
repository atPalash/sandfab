# User tools install at first use, not at image build

Sandfab's image no longer installs Copilot CLI, Claude Code, Kiro CLI,
`gh`, `glab`, Caveman, or Matt Pocock skills at build time. The first-use
wizard (`fuw.py`) installs the tools the user selects into a persistent
`sandfab-tools` volume at `~/.local` and then logs them in, keeping the
image lighter and letting users install or edit only what they need.
Node.js stays in the base image. The cost is that setup needs network at
first use and a rebuild requires rerunning the wizard, while logins in
their existing volumes survive rebuilds.
