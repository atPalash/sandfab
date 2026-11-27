FROM ubuntu:22.04

# Build arguments
ARG DEBIAN_FRONTEND=noninteractive

# Install general dev tooling + VNC
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    clangd \
    cmake \
    curl \
    debianutils \
    dos2unix \
    file \
    jq \
    fontconfig \
    g++ \
    gcc \
    gdb \
    git \
    iputils-ping \
    less \
    libacl1 \
    libsecret-1-0 \
    procps \
    locales \
    net-tools \
    ninja-build \
    novnc \
    openbox \
    openjdk-17-jdk \
    openssh-client \
    pylint \
    python3 \
    python3-pip \
    python3-venv \
    ripgrep \
    socat \
    sudo \
    tigervnc-standalone-server \
    tigervnc-tools \
    unzip \
    vim \
    websockify \
    wget \
    xfonts-base \
    xterm \
    xz-utils \
    zstd \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Configure locale to en_US.UTF-8
RUN echo 'en_US.UTF-8 UTF-8' >> /etc/locale.gen && \
    locale-gen en_US.UTF-8
ENV LANG=en_US.UTF-8
ENV LC_ALL=en_US.UTF-8

# Trust corporate TLS-inspection proxy CAs (synced into certs/ by sandfab.sh build)
COPY certs/ /usr/local/share/ca-certificates/
RUN update-ca-certificates
ENV NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt

# Node.js 22 (Ubuntu's nodejs is too old for Copilot CLI) + Copilot CLI
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @github/copilot \
    && npm cache clean --force \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Python venv for the factory pipeline runner
COPY factory/requirements.txt /tmp/factory-requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/factory-requirements.txt \
    && rm /tmp/factory-requirements.txt
ENV PATH=/opt/venv/bin:$PATH

COPY sandfab.sh /usr/local/bin/sandfab
RUN chmod 755 /usr/local/bin/sandfab

# Fixed non-root user; rootless podman maps the host user onto it with
# --userns=keep-id:uid=1000,gid=1000
RUN groupadd -g 1000 sandfab \
    && useradd -u 1000 -g 1000 -m -s /bin/bash sandfab \
    && echo "sandfab ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# Baked into the (writable, container-only) home volume on first start
COPY --chown=1000:1000 factory /home/sandfab/factory
RUN mkdir -p /home/sandfab/work && chown 1000:1000 /home/sandfab/work

# Set working directory to user home
WORKDIR /home/sandfab

# Switch to non-root user
USER sandfab

CMD ["sandfab", "start"]
