# Ubuntu 24.04 ships Python 3.12 (22.04 had 3.10; dri needs >=3.11).
FROM ubuntu:24.04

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
# ubuntu:24.04 ships a default 'ubuntu' user at uid/gid 1000; remove it first.
RUN (userdel -r ubuntu 2>/dev/null || true) \
    && (groupdel ubuntu 2>/dev/null || true) \
    && groupadd -g 1000 sandfab \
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

# Node is the installer runtime. fuw.py installs optional clients as sandfab.
# Download the setup script first so a curl failure stops the build.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x -o /tmp/nodesource-setup.sh \
    && bash /tmp/nodesource-setup.sh \
    && rm -f /tmp/nodesource-setup.sh \
    && apt-get install -y --no-install-recommends nodejs \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

ENV PATH=/home/sandfab/.local/bin:$PATH
ENV NPM_CONFIG_CACHE=/home/sandfab/.cache/npm

# Missing optional helpers should silently decline a credential request.
RUN git config --system --add credential.helper '!helper() { if command -v glab >/dev/null; then glab auth git-credential "$@"; fi; }; helper' \
    && git config --system --add credential.https://github.com.helper '!helper() { if command -v gh >/dev/null; then gh auth git-credential "$@"; fi; }; helper'

# Git completion for interactive login shells (dashboard Terminals and
# `podman compose exec sandfab bash -l` are both `bash -l`, which sources /etc/profile.d/*.sh).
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

WORKDIR /home/sandfab
USER sandfab
RUN mkdir -p .local/bin .codex .agents .claude .kiro .copilot .config

EXPOSE 8000

CMD ["python3", "-m", "sandfab.main"]
