#!/usr/bin/env bash
# Build and run the sandfab container with plain podman (no compose needed).
#   ./sandfab.sh build        build the image
#   ./sandfab.sh up           start the long-lived container (no web server)
#   ./sandfab.sh add <src> [dest]  copy a file/dir into the work volume (no rebuild)
#   ./sandfab.sh <name> run   run a pipeline in your terminal (interactive)
#   ./sandfab.sh <name> status show pipeline run status
#   ./sandfab.sh <name> attach reattach to a detached pipeline
#   ./sandfab.sh <name> cancel cancel a running pipeline
#   ./sandfab.sh <name> duplicate <new-name> duplicate a pipeline definition
#   ./sandfab.sh list         list available pipelines
#   ./sandfab.sh view [pipelines|terminals|analytics] open the web UI in a browser
#   ./sandfab.sh shell        open a bash shell in the running container
#   ./sandfab.sh down         stop and remove the container (work volume kept)
#   ./sandfab.sh reset        down + delete the work volume (all runs/outputs)
#
# SANDFAB_IMAGE selects the image (e.g. a registry image after `podman pull`).
#
# There is no browser UI in this MVP: the pipeline view is rendered in the
# terminal. `up` starts a keep-alive container; `<name> run` execs into it and runs
# `sandfab <name> run` with an interactive TTY. Press Ctrl-A then d in the
# dashboard to detach the whole pipeline without stopping it; use
# `sandfab <name> status` or `sandfab <name> attach` afterward.
#
# Filesystem: the container root is writable so jobs can `sudo` and install
# packages; those changes persist for the life of this long-lived container and
# reset on the next build/up. PERSISTENT stores are the named volumes:
# sandfab-work at /home/sandfab/work (the engine's HOME), the AI CLI login
# volumes, sandfab-config, and sandfab-tools at ~/.local (user tools installed
# by fuw.py; `reset` keeps it). The host is
# protected by rootless podman + --userns=keep-id, not by a read-only rootfs:
# no read-write host bind mounts are added, so the container cannot write host
# files.
set -euo pipefail

NAME=sandfab
VOLUME=sandfab-work
IMAGE=${SANDFAB_IMAGE:-sandfab:latest}

usage() {
    sed -n '2,16p' "$0"
    exit "${1:-1}"
}

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ] || [ "${1:-}" = "help" ]; then
    usage 0
fi

build() {
    cd "$(dirname "$0")"
    podman image prune -f
    podman build -t "$IMAGE" .
}

up() {
    local port="${SANDFAB_PORT:-8000}"
    podman run -d --name "$NAME" \
        --userns=keep-id:uid=1000,gid=1000 \
        --user 1000:1000 \
        -p "127.0.0.1:${port}:8000" \
        -v "$VOLUME":/home/sandfab/work \
        -v sandfab-copilot:/home/sandfab/.copilot \
        -v sandfab-claude:/home/sandfab/.claude \
        -v sandfab-kiro:/home/sandfab/.kiro \
        -v sandfab-config:/home/sandfab/.config \
        -v sandfab-tools:/home/sandfab/.local \
        -e HOME=/home/sandfab \
        -e SANDFAB_WORK_ROOT=/home/sandfab/work \
        -e SANDFAB_PORT=8000 \
        -e PYTHONDONTWRITEBYTECODE=1 \
        "$IMAGE" >/dev/null
    echo "sandfab is up:"
    echo "  Dashboard: http://localhost:${port}"
    echo "  CLI:       ./sandfab.sh demo run | ./sandfab.sh list"
}

add() {
    # Copy a host file OR directory into the persistent work volume, like `cp`.
    # Existing files are overwritten (update); directories are merged.
    #   ./sandfab.sh add <src> [dest]
    #     <src>   host file or directory to copy in
    #     [dest]  destination DIRECTORY inside the work volume (/home/sandfab/work).
    #             Relative paths resolve under the work root; the item keeps its
    #             own basename inside <dest>. Default: a .yml/.yaml FILE lands in
    #             definitions/ (runnable by name); anything else lands at the work
    #             root.
    local src="${1:-}"
    local dest="${2:-}"
    if [ -z "$src" ]; then
        echo "usage: ./sandfab.sh add <src-file-or-dir> [dest-dir-under-work]" >&2
        exit 1
    fi
    if [ ! -e "$src" ]; then
        echo "no such file or directory: $src" >&2
        exit 1
    fi
    # Default destination directory inside the work volume.
    if [ -z "$dest" ]; then
        if [ -f "$src" ]; then
            case "$src" in
            *.yml | *.yaml) dest="definitions" ;;
            esac
        fi
        dest="${dest:-.}"
    fi
    # Keep the destination strictly inside the work volume: drop any leading
    # work-root prefix or slash, and refuse paths that climb out with '..'.
    dest="${dest#/home/sandfab/work/}"
    dest="${dest#/}"
    dest="${dest:-.}"
    case "/$dest/" in
    */../*) echo "refusing dest with '..': $dest" >&2; exit 1 ;;
    esac
    # Stream via tar so files AND directories copy with structure intact, then
    # extract as the sandfab user (avoids podman-cp ownership quirks under
    # keep-id). Extracting into <dest> gives cp-into-directory semantics.
    local base parent
    base="$(basename "$src")"
    parent="$(cd "$(dirname "$src")" && pwd)"
    tar -C "$parent" -cf - "$base" \
        | podman exec -i -w /home/sandfab/work "$NAME" \
            bash -c 'mkdir -p "$1" && tar -C "$1" -xf -' _ "$dest"
    local shown="${dest%/}"
    [ "$shown" = "." ] && shown=""
    echo "copied: ${shown:+$shown/}$base"
    case "$base" in
    *.yml | *.yaml)
        if [ "${dest%/}" = "definitions" ]; then
            echo "run it with:  ./sandfab.sh ${base%.*} run"
        fi
        ;;
    esac
}

pipeline_command() {
    local pipeline="$1"
    local command="$2"
    shift 2
    local -a env_args=()
    # Pass a repository-scoped GitLab token only when the caller supplied one.
    # The token is never written to the image, pipeline definition, or logs.
    if [ -n "${GITLAB_TOKEN:-}" ]; then
        env_args=(-e GITLAB_TOKEN)
    fi
    podman exec "${env_args[@]}" -it -w /home/sandfab/work "$NAME" sandfab "$pipeline" "$command" "$@"
}

list_pipelines() {
    podman exec -i -w /home/sandfab/work "$NAME" sandfab list
}

shell() {
    podman exec -it -w /home/sandfab/work "$NAME" bash -l
}

view_ui() {
    local port="${SANDFAB_PORT:-8000}"
    local target="${1:-pipelines}"
    case "$target" in
    pipelines) target="pipelines" ;;
    terminal | terminals) target="terminals" ;;
    analytics) target="analytics" ;;
    *)
        echo "usage: ./sandfab.sh view [pipelines|terminals|analytics]" >&2
        exit 1
        ;;
    esac
    local url="http://localhost:${port}/${target}"
    echo "$url"
    if command -v xdg-open >/dev/null 2>&1; then
        xdg-open "$url" >/dev/null 2>&1 &
    fi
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

cmd="${1:-}"
shift || true
case "$cmd" in
build | up | shell | down | reset) "$cmd" ;;
add) add "$@" ;;
list) list_pipelines ;;
view) view_ui "$@" ;;
*)
    case "${1:-}" in
    run | status | attach | cancel | duplicate)
        pipeline_command "$cmd" "$@"
        ;;
    *)
        usage
        ;;
    esac
esac
