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
# COPY certs/*.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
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

# --- Node.js runtime -----------------------------------------------------
# Node 22 stays in the base image (jobs may use it). The AI/forge user tools
# (Copilot, Claude Code, Kiro, gh, glab) and skill packs (Caveman, Matt
# Pocock skills) are NOT baked in: the first-use wizard (fuw.py) installs
# only what the user selects, user-locally into ~/.local (the sandfab-tools
# volume), with version pins as constants in fuw.py.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
ENV PATH=/home/sandfab/.local/bin:$PATH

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
