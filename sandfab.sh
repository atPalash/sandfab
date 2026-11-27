#!/usr/bin/env bash
# Build and run the sandfab container with plain podman (no compose provider needed).
#   ./sandfab.sh build   build the image
#   ./sandfab.sh up      start the container with VNC desktop + factory web UI
#   ./sandfab.sh down    stop and remove the container (home volume is kept)
#   ./sandfab.sh reset   down + delete the home volume (Copilot login, ~/work, runs)
#
# SANDFAB_IMAGE selects the image (e.g. a registry image after `podman pull`).
# HOST_READ_DIR (default: the directory you run this from) is mounted read-only at
# /host. It must not contain other mounts: podman 5.4 has no recursive read-only
# bind, so submounts would stay writable; `up` refuses such directories.
# NOVNC_PORT (default 6080), FACTORY_PORT (default 8765) and VNC_DISPLAY (default 1,
# port 5900+N) are bound on 127.0.0.1 of the host; change them if already in use.
#
# The image also contains this script; `sandfab start` is the container's main process.
set -euo pipefail

NAME=sandfab
VOLUME=sandfab-home
IMAGE=${SANDFAB_IMAGE:-sandfab:latest}
NOVNC_PORT=${NOVNC_PORT:-6080}
FACTORY_PORT=${FACTORY_PORT:-8765}
VNC_DISPLAY=${VNC_DISPLAY:-1}

usage() {
    sed -n '2,6p' "$0"
    exit 1
}

build() {
    cd "$(dirname "$0")"
    rm -rf certs && mkdir -p certs
    find /usr/local/share/ca-certificates -name '*.crt' -exec cp {} certs/ \; 2>/dev/null || true
    podman build -t "$IMAGE" .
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

    local ssh_args=()
    if [ -n "${SSH_AUTH_SOCK:-}" ] && [ -S "$SSH_AUTH_SOCK" ]; then
        ssh_args=(-v "$SSH_AUTH_SOCK:/run/ssh-agent.sock" -e SSH_AUTH_SOCK=/run/ssh-agent.sock)
    fi
    podman run -d --name "$NAME" \
        --userns=keep-id:uid=1000,gid=1000 \
        --user 1000:1000 \
        --network host \
        --shm-size 2g \
        --cap-drop SYS_ADMIN --cap-drop SYS_MODULE --cap-drop SYS_PTRACE --cap-drop DAC_READ_SEARCH \
        -v "$HOST_READ_DIR":/host:ro \
        -v "$VOLUME":/home/sandfab \
        "${ssh_args[@]}" \
        -e NOVNC_PORT="$NOVNC_PORT" -e FACTORY_PORT="$FACTORY_PORT" -e VNC_DISPLAY="$VNC_DISPLAY" \
        "$IMAGE" >/dev/null

    local pw=""
    for _ in $(seq 30); do
        pw=$(podman exec "$NAME" cat /home/sandfab/.vnc/password.txt 2>/dev/null) && break
        sleep 0.5
    done
    echo "sandfab is up (/host = $HOST_READ_DIR, read-only)"
    echo "  Desktop: http://127.0.0.1:$NOVNC_PORT/vnc.html  (password: ${pw:-see ~/.vnc/password.txt})"
    echo "  Factory: http://127.0.0.1:$FACTORY_PORT"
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

vnc_password() {
    local vnc_dir="$HOME/.vnc" pw
    mkdir -p "$vnc_dir"
    chmod 700 "$vnc_dir"
    # Host networking exposes the ports to other local users, so require a password.
    if [ ! -s "$vnc_dir/passwd" ]; then
        pw=$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 8 || true)
        echo "$pw" | vncpasswd -f >"$vnc_dir/passwd"
        echo "$pw" >"$vnc_dir/password.txt"
        chmod 600 "$vnc_dir/passwd" "$vnc_dir/password.txt"
    fi
}

start_vnc() {
    local vnc_port=$((5900 + VNC_DISPLAY))
    Xtigervnc ":$VNC_DISPLAY" -localhost -rfbport "$vnc_port" \
        -rfbauth "$HOME/.vnc/passwd" -SecurityTypes VncAuth \
        -geometry "${VNC_GEOMETRY:-1920x1080}" -depth 24 \
        >"$LOG_DIR/xvnc.log" 2>&1 &
    for _ in $(seq 50); do
        [ -S "/tmp/.X11-unix/X$VNC_DISPLAY" ] && break
        sleep 0.1
    done
    DISPLAY=":$VNC_DISPLAY" openbox >"$LOG_DIR/openbox.log" 2>&1 &
    websockify --web /usr/share/novnc "127.0.0.1:$NOVNC_PORT" "127.0.0.1:$vnc_port" \
        >"$LOG_DIR/novnc.log" 2>&1 &
}

start_factory() {
    (cd "$HOME/factory" && PORT="$FACTORY_PORT" DISPLAY=":$VNC_DISPLAY" exec python app.py) \
        >"$LOG_DIR/factory.log" 2>&1 &
}

start() {
    LOG_DIR="$HOME/.local/state/sandfab"
    mkdir -p "$LOG_DIR"
    trap 'kill $(jobs -p) 2>/dev/null; wait; exit 0' TERM INT
    vnc_password
    start_vnc
    start_factory
    sleep infinity &
    wait
}

case "${1:-}" in
build | up | down | reset | start) "$1" ;;
*) usage ;;
esac
