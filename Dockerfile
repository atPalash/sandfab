FROM ubuntu:22.04

ARG DEBIAN_FRONTEND=noninteractive

# Base: the Python runtime, a venv builder, bash, CA certs, procps, and sudo.
# sudo lets jobs install packages at run time (apt-get update is stripped, so a
# job runs `sudo apt-get update` first). The container root is writable; the
# host stays protected by rootless Podman + --userns=keep-id, not by a
# read-only rootfs.
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    git \
    gnupg \
    jq \
    nano \
    procps \
    python3 \
    python3-venv \
    tmux \
    sudo \
    unzip \
    vim \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Corporate (GE) root CAs: this network uses a TLS-intercepting proxy whose CA
# the clean Ubuntu image does not trust, so HTTPS to NodeSource / npm / kiro.dev
# fails. Add the CAs to the system trust store before any HTTPS build step.
# The certs come from the `certs` build context (see compose.yaml), which
# defaults to the host's /usr/local/share/ca-certificates.
COPY --from=certs . /tmp/host-certs/
RUN find /tmp/host-certs -name '*.crt' -exec cp {} /usr/local/share/ca-certificates/ \; \
    && rm -rf /tmp/host-certs \
    && update-ca-certificates
# Node/npm use their own bundle, not the system store, so point them at ours.
ENV NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt

# Fixed non-root user; rootless podman maps the host user onto it with
# --userns=keep-id:uid=1000,gid=1000. Passwordless sudo lets jobs install
# packages; under the user namespace, in-container root is still only the
# unprivileged host user, so this grants no host access.
RUN groupadd -g 1000 sandfab \
    && useradd -u 1000 -g 1000 -m -s /bin/bash sandfab \
    && echo 'sandfab ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/sandfab \
    && chmod 0440 /etc/sudoers.d/sandfab

# Python venv for the engine; pip installs the pinned requirements into it.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
ENV PATH=/opt/venv/bin:$PATH
ENV HOME=/home/sandfab
ENV SANDFAB_WORK_ROOT=/home/sandfab/work

# --- AI CLIs (for testing jobs that call AI tools) -----------------------
# GitHub Copilot CLI (invoked as `copilot`) needs Node.js 22+; install it from
# NodeSource, then the npm package globally. Requires a GitHub account with a
# Copilot subscription and a `copilot` login at run time.
ARG CLAUDE_CODE_VERSION=2.1.337
ARG CAVEMAN_VERSION=v5.1.0
RUN curl -fsSL https://deb.nodesource.com/setup_22.x -o /tmp/nodesource-setup.sh \
    && bash /tmp/nodesource-setup.sh \
    && rm -f /tmp/nodesource-setup.sh \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @github/copilot \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Caveman installs its complete client integrations (skills, commands, hooks,
# and agents) for the terminal clients already present in this image.
RUN curl -fsSL \
    "https://raw.githubusercontent.com/JuliusBrussee/caveman/${CAVEMAN_VERSION}/install.sh" \
    -o /tmp/caveman-install.sh \
    && chmod 0755 /tmp/caveman-install.sh \
    && mkdir -p /tmp/caveman-npm-cache \
    && chown -R sandfab:sandfab /tmp/caveman-npm-cache \
    && su sandfab -c \
    "HOME=/home/sandfab NPM_CONFIG_CACHE=/tmp/caveman-npm-cache \
    bash /tmp/caveman-install.sh \
    --only claude --only copilot --only kiro --non-interactive" \
    && rm -rf /tmp/caveman-install.sh /tmp/caveman-npm-cache

# Kiro CLI (standalone binary, invoked as `kiro-cli`). The official installer is
# a remote script; install it into the sandfab user's ~/.local so no root is
# needed at run time. Authenticate at run time via social login.
RUN su sandfab -c 'curl -fsSL https://cli.kiro.dev/install | HOME=/home/sandfab bash'
ENV PATH=/home/sandfab/.local/bin:$PATH

# GitLab CLI (`glab`): issues and merge requests from jobs. Not in Ubuntu 22.04's
# apt, so install the pinned release .deb. Authenticate at run time with
# `glab auth login` (token stored in the sandfab user's HOME).
ARG GLAB_VERSION=1.58.0
RUN curl -fsSL -o /tmp/glab.deb \
    "https://gitlab.com/gitlab-org/cli/-/releases/v${GLAB_VERSION}/downloads/glab_${GLAB_VERSION}_linux_amd64.deb" \
    && dpkg -i /tmp/glab.deb \
    && rm -f /tmp/glab.deb \
    && su sandfab -c 'HOME=/home/sandfab glab config set git_protocol https -g'
# GitHub CLI (`gh`): issues and pull requests from jobs. Pinned release .deb;
# authenticate at run time with `gh auth login`.
ARG GH_VERSION=2.80.0
RUN curl -fsSL -o /tmp/gh.deb \
    "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.deb" \
    && dpkg -i /tmp/gh.deb \
    && rm -f /tmp/gh.deb

# Let git use the CLIs' logins over HTTPS, so users only run `glab auth login` /
# `gh auth login` once (no tokens in the YAML or .git/config). Each helper stays
# silent for hosts it has no login for, so git then falls back to prompting.
RUN git config --system --add credential.helper '!glab auth git-credential' \
    && git config --system --add credential.https://github.com.helper '!gh auth git-credential'

# Git completion for interactive login shells (dashboard Terminals and
# `./sandfab.sh shell` are both `bash -l`, which sources /etc/profile.d/*.sh).
# Source the completion file shipped by the git package itself; the guard
# skips silently if it is ever missing, and the prompt (PS1) is untouched.
# The build-time `test -r` fails the build if the path ever moves.
RUN test -r /usr/share/bash-completion/completions/git \
    && printf '%s\n' \
    'if [ -r /usr/share/bash-completion/completions/git ]; then' \
    '    . /usr/share/bash-completion/completions/git' \
    'fi' \
    > /etc/profile.d/git-completion.sh \
    && chmod 0644 /etc/profile.d/git-completion.sh

# Engine code, bundled tools, and example pipelines (read-only under /opt);
# PYTHONPATH makes the package importable. Normalize permissions: source
# files may carry restrictive host modes (0600), which the non-root sandfab
# user could not read under --userns=keep-id. Make the tree world-readable;
# drop copied bytecode.
COPY sandfab /opt/sandfab/sandfab
COPY tools /opt/sandfab/tools
COPY examples /opt/sandfab/examples
COPY fuw.py /usr/local/bin/fuw.py
RUN find /opt/sandfab/sandfab /opt/sandfab/tools \
        -name __pycache__ -type d -prune -exec rm -rf {} + \
    && chmod -R a+rX /opt/sandfab \
    && chmod 0755 /usr/local/bin/fuw.py
ENV PYTHONPATH=/opt/sandfab
ENV PYTHONDONTWRITEBYTECODE=1

# `sandfab` command wrapper so jobs/users run `sandfab <name> run`.
RUN printf '#!/bin/sh\nexec python3 -m sandfab.cli "$@"\n' > /usr/local/bin/sandfab \
    && chmod 0755 /usr/local/bin/sandfab

WORKDIR /home/sandfab
USER sandfab

EXPOSE 8000

# Run the Sandfab web dashboard by default (CLI commands still work via exec).
CMD ["python3", "-m", "sandfab.web"]
