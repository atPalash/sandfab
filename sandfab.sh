#!/usr/bin/env bash
# Build and run the sandfab container with plain podman (no compose provider needed).
#   ./sandfab.sh build   build the image
#   ./sandfab.sh up      start the container with the web UI (terminals are WebSockets)
#   ./sandfab.sh shell   open a bash shell in the running container
#   ./sandfab.sh down    stop and remove the container (work volume is kept)
#   ./sandfab.sh reset   down + delete the work volume (all runs and outputs)
#
# SANDFAB_IMAGE selects the image (e.g. a registry image after `podman pull`).
# Networking: the container has its own private network. A SINGLE port is published:
# `up` takes the first free host port in [SANDFAB_PORT (default 8000), 9000) and maps
# it to the web UI (container port 8000). SANDFAB_HOSTNAME (default: hostname -f) is
# the host name shown in the printed URL.
#
# Filesystem: the root filesystem is read-only. The only persistent writable location
# is the named volume sandfab-work mounted at /home/sandfab/work; /tmp and /run are
# small container-local ephemeral tmpfses. The engine's HOME is the work volume.
set -euo pipefail

NAME=sandfab
VOLUME=sandfab-work
IMAGE=${SANDFAB_IMAGE:-sandfab:latest}
SANDFAB_PORT=${SANDFAB_PORT:-8000}
PORT_MAX=9000
APP_PORT=8000

usage() {
    sed -n '2,6p' "$0"
    exit 1
}

build() {
    cd "$(dirname "$0")"
    podman build -t "$IMAGE" .
}

port_in_use() {
    ss -Htln "sport = :$1" | grep -q .
}

# Print the first free port P in [SANDFAB_PORT, PORT_MAX).
free_port() {
    local p
    for ((p = SANDFAB_PORT; p < PORT_MAX; p++)); do
        if ! port_in_use "$p"; then
            echo "$p"
            return
        fi
    done
    echo "no free port between $SANDFAB_PORT and $PORT_MAX" >&2
    return 1
}

up() {
    local port
    port=$(free_port)

    podman run -d --name "$NAME" \
        --userns=keep-id:uid=1000,gid=1000 \
        --user 1000:1000 \
        --read-only \
        --tmpfs /tmp:rw,nosuid,nodev,size=256m \
        --tmpfs /run:rw,nosuid,nodev,size=16m \
        -v "$VOLUME":/home/sandfab/work \
        -p "$port:$APP_PORT" \
        -e HOME=/home/sandfab/work \
        -e PYTHONDONTWRITEBYTECODE=1 \
        "$IMAGE" >/dev/null

    local host=${SANDFAB_HOSTNAME:-$(hostname -f 2>/dev/null || hostname)}
    echo "sandfab is up"
    echo "  Web UI: http://$host:$port"
}

shell() {
    podman exec -it -w /home/sandfab/work "$NAME" bash -l
}

down() {
    podman rm -f -t 10 "$NAME" >/dev/null 2>&1 || true
    echo "sandfab stopped and removed (work volume kept)"
}

reset() {
    podman rm -f -t 10 "$NAME" >/dev/null 2>&1 || true
    podman volume rm -f "$VOLUME" >/dev/null 2>&1 || true
    echo "sandfab removed and work volume deleted"
}

case "${1:-}" in
build | up | shell | down | reset) "$1" ;;
*) usage ;;
esac
