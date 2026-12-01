FROM ubuntu:22.04

ARG DEBIAN_FRONTEND=noninteractive

# Slim base: the Python runtime, a venv builder, bash, CA certs, and procps for
# interactive debugging inside the container. No compilers/build tooling.
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    procps \
    python3 \
    python3-venv \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Fixed non-root user; rootless podman maps the host user onto it with
# --userns=keep-id:uid=1000,gid=1000.
RUN groupadd -g 1000 sandfab \
    && useradd -u 1000 -g 1000 -m -s /bin/bash sandfab

# Python venv for the engine; pip installs the pinned requirements into it.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
ENV PATH=/opt/venv/bin:$PATH

# Engine code (read-only under /opt); PYTHONPATH makes it importable.
COPY sandfab /opt/sandfab/sandfab
ENV PYTHONPATH=/opt/sandfab
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /home/sandfab
USER sandfab

CMD ["python", "-m", "uvicorn", "sandfab.app:app", "--host", "0.0.0.0", "--port", "8000"]
