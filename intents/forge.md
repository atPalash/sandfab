# sandfab — Forge access (git, glab, gh) Intent

Requirement: pipelines can work on repositories that live inside the container
(clone, read issues, push, open merge/pull requests) using **tokens over
HTTPS**. SSH and host ssh-agent forwarding are out of scope. Sandfab itself
does not handle credentials; the user authenticates once in a terminal.

## 1. Scope

- The container image provides `git` only. `glab` (GitLab) and `gh`
  (GitHub) are user tools installed by the first-use wizard (`fuw.py`)
  into `~/.local` (the `sandfab-tools` volume), along with the git
  credential helpers below.
- Authentication is a **one-time manual step** per container, done from
  `./sandfab.sh shell` (or the dashboard Terminal via `fuw.py`).
  Pipelines contain no credentials.
- No SSH: the image has no `ssh` client, and no host socket is mounted. This
  keeps the "no host bind mounts" boundary of `terminal.md` §4 intact.

## 2. Wizard configuration (non-secret, installed by `fuw.py`)

- `glab` and `gh` are installed user-locally from pinned release tarballs
  (`GLAB_VERSION`, `GH_VERSION` constants in `fuw.py`) into `~/.local`.
- The wizard adds the matching user-level git credential helper when the
  CLI is installed (and reapplies it on reruns while the CLI is present):
  - `glab auth git-credential` for any host — silent for hosts with no login;
  - `gh auth git-credential` for `https://github.com`.
- The wizard defaults `glab` global `git_protocol` to `https`. (`gh` already
  defaults to `https`.) Plain git with neither CLI installed keeps clean
  unauthenticated behaviour.

## 3. User setup (once, after each container rebuild)

    glab auth login --hostname <host> --git-protocol https --token <token>
    gh auth login --hostname github.com --git-protocol https --with-token < token.txt
    git clone https://<host>/group/repo.git ~/work/repos/<name>

- Clone with the **HTTPS** URL, never `git@host:…`.
- Keep repositories under `~/work` so they survive rebuilds.
- Pass tokens via stdin or the interactive prompt, not the command line, so
  they stay out of shell history.

## 4. Token guidance

- Prefer a token scoped as narrowly as the use allows: a project access token
  (GitLab, Developer role, `api` scope) or a fine-grained PAT limited to the
  repository (GitHub). Use a short expiry.
- Both CLIs store **one login per host**, not per repository. A project token
  only works for its own project; for several projects on one host use a
  group/organisation token or switch tokens per pipeline with `GITLAB_TOKEN` /
  `GH_TOKEN`.
- Self-managed GitLab has no built-in OAuth application, so web login fails;
  use a token.

## 5. Using it in pipelines

- Jobs run the CLIs directly (`glab issue list -O json`, `glab mr create`,
  `gh issue list --json …`, `gh pr create`) from inside the repository
  directory, which selects the project from its git remote.
- Jobs receive a minimal environment, so credentials must come from the CLIs'
  stored logins, not from host environment variables.
- Stage-to-stage data flows through the stage handoff (`handoff.md`: each
  job's `result.md` becomes the next stage's inputs). AI clients run in the job
  directory, where their brief and inputs are, and get the repository with
  `--add-dir`; nothing is written into the repository.
  The repository itself is shared by path, so edits made in one stage are
  already on disk for the next.
- Example: `examples/fix-repo.yml` (analyze → fix → verify → merge request).

## 6. Limits and residual risk

- Logins live in `~/.config/glab-cli` and `~/.config/gh`, on the persistent
  `sandfab-config` volume, so they survive rebuilds and `reset`. The CLIs
  themselves live in `~/.local` (`sandfab-tools`); after a rebuild that
  loses image-layer binaries, rerun `fuw.py` to reinstall them.
- There is no isolation between jobs (`terminal.md` §4): any job can use the
  stored token. Raw `console.log` is not redacted (`handoff.md`), so jobs
  must never print a token.
- Parallel jobs editing one repository can conflict; use one editing job per
  stage and a dedicated branch.
- The release packages are `amd64` only.
