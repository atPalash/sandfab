#!/usr/bin/env bash
# Build and run the sandfab container with plain podman (no compose provider needed).
#   ./sandfab.sh build   build the image
#   ./sandfab.sh up      start the container with the factory web UI + web terminal
#   ./sandfab.sh shell   open a bash shell in the running container
#   ./sandfab.sh down    stop and remove the container (home volume is kept)
#   ./sandfab.sh reset   down + delete the home volume (Copilot login, ~/work, runs)
#
# SANDFAB_IMAGE selects the image (e.g. a registry image after `podman pull`).
# HOST_READ_DIR (default: the directory you run this from) is mounted read-only at
# /host. It must not contain other mounts: podman 5.4 has no recursive read-only
# bind, so submounts would stay writable; `up` refuses such directories.
# Networking: the container has its own private network. Only two ports are
# published: `up` takes the first two consecutive free host ports between
# SANDFAB_PORT (default 8000) and 9000 and maps them to the factory web UI
# (container port 8000) and the web terminal (container port 8001). They are
# reachable from the network; both require SANDFAB_PASSWORD (default gehealthcare).
# SANDFAB_HOSTNAME (default: hostname -f) is the host name shown in the printed URLs.
#
# The image also contains this script; `sandfab start` is the container's main process.
set -euo pipefail

NAME=sandfab
VOLUME=sandfab-home
IMAGE=${SANDFAB_IMAGE:-sandfab:latest}
SANDFAB_PORT=${SANDFAB_PORT:-8000}
PORT_MAX=9000
FACTORY_PORT=8000
TERMINAL_PORT=8001
SANDFAB_PASSWORD=${SANDFAB_PASSWORD:-gehealthcare}

usage() {
    sed -n '2,7p' "$0"
    exit 1
}

build() {
    cd "$(dirname "$0")"
    rm -rf certs && mkdir -p certs
    find /usr/local/share/ca-certificates -name '*.crt' -exec cp {} certs/ \; 2>/dev/null || true
    podman build -t "$IMAGE" .
}

port_in_use() {
    ss -Htln "sport = :$1" | grep -q .
}

# Print the first port P in [SANDFAB_PORT, PORT_MAX) where P and P+1 are both free.
free_port_pair() {
    local p
    for ((p = SANDFAB_PORT; p < PORT_MAX; p++)); do
        if ! port_in_use "$p" && ! port_in_use $((p + 1)); then
            echo "$p"
            return
        fi
    done
    echo "no two consecutive free ports between $SANDFAB_PORT and $PORT_MAX" >&2
    return 1
}

check_read_dir() {
    if findmnt -rn -o TARGET | grep -q "^${HOST_READ_DIR%/}/"; then
        echo "Refusing: $HOST_READ_DIR contains other mounts that would stay writable:" >&2
        findmnt -rn -o TARGET | grep "^${HOST_READ_DIR%/}/" | head -5 >&2
        exit 1
    fi
}

up() {
    HOST_READ_DIR=$(realpath "${HOST_READ_DIR:-$PWD}")
    check_read_dir

    local factory_port terminal_port
    factory_port=$(free_port_pair)
    terminal_port=$((factory_port + 1))

    local ssh_args=()
    if [ -n "${SSH_AUTH_SOCK:-}" ] && [ -S "$SSH_AUTH_SOCK" ]; then
        ssh_args=(-v "$SSH_AUTH_SOCK:/run/ssh-agent.sock" -e SSH_AUTH_SOCK=/run/ssh-agent.sock)
    fi
    podman run -d --name "$NAME" \
        --userns=keep-id:uid=1000,gid=1000 \
        --user 1000:1000 \
        -p "$factory_port:$FACTORY_PORT" -p "$terminal_port:$TERMINAL_PORT" \
        --shm-size 2g \
        --cap-drop SYS_ADMIN --cap-drop SYS_MODULE --cap-drop SYS_PTRACE --cap-drop DAC_READ_SEARCH \
        -v "$HOST_READ_DIR":/host:ro \
        -v "$VOLUME":/home/sandfab \
        "${ssh_args[@]}" \
        -e SANDFAB_PASSWORD="$SANDFAB_PASSWORD" \
        "$IMAGE" >/dev/null

    local host=${SANDFAB_HOSTNAME:-$(hostname -f 2>/dev/null || hostname)}
    echo "sandfab is up (/host = $HOST_READ_DIR, read-only)"
    echo "  Factory:  http://$host:$factory_port"
    echo "  Terminal: http://$host:$terminal_port"
    echo "  Login:    user sandfab, password $SANDFAB_PASSWORD"
}

shell() {
    podman exec -it -w /home/sandfab/work "$NAME" bash -l
}

down() {
    podman rm -f -t 10 "$NAME" >/dev/null 2>&1 || true
    echo "sandfab stopped and removed (home volume kept)"
}

reset() {
    podman rm -f -t 10 "$NAME" >/dev/null 2>&1 || true
    podman volume rm -f "$VOLUME" >/dev/null 2>&1 || true
    echo "sandfab removed and home volume deleted"
}

# --- inside the container ---

# Refresh the factory code from the image; user data (pipelines.json, runs/) is kept.
sync_factory() {
    mkdir -p "$HOME/factory"
    tar -C /opt/factory --exclude=./pipelines.json --exclude=./runs -cf - . | tar -C "$HOME/factory" -xf -
    [ -e "$HOME/factory/pipelines.json" ] || cp /opt/factory/pipelines.json "$HOME/factory/"
}

start_factory() {
    (cd "$HOME/factory" && HOST=0.0.0.0 PORT="$FACTORY_PORT" FACTORY_PASSWORD="$SANDFAB_PASSWORD" \
        exec python app.py) >"$LOG_DIR/factory.log" 2>&1 &
}

start_terminal() {
    local writable=()
    # ttyd >= 1.7 is read-only unless -W is given; older versions are writable by default.
    ttyd --help 2>&1 | grep -q -- '--writable' && writable=(-W)
    (cd "$HOME/work" && exec ttyd -p "$TERMINAL_PORT" -c "sandfab:$SANDFAB_PASSWORD" \
        "${writable[@]}" -t titleFixed=sandfab bash -l) >"$LOG_DIR/terminal.log" 2>&1 &
}

start() {
    LOG_DIR="$HOME/.local/state/sandfab"
    mkdir -p "$LOG_DIR" "$HOME/work"
    trap 'kill $(jobs -p) 2>/dev/null; wait; exit 0' TERM INT
    sync_factory
    start_factory
    start_terminal
    sleep infinity &
    wait
}

case "${1:-}" in
build | up | shell | down | reset | start) "$1" ;;
*) usage ;;
esac
