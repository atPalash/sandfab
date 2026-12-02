#!/usr/bin/env bash
# Build and run the sandfab container with plain podman (no compose needed).
#   ./sandfab.sh build        build the image
#   ./sandfab.sh up           start the long-lived container (no web server)
#   ./sandfab.sh add <src> [dest]  copy a file/dir into the work volume (no rebuild)
#   ./sandfab.sh run <name>   run a pipeline in your terminal (interactive)
#   ./sandfab.sh list         list available pipelines
#   ./sandfab.sh shell        open a bash shell in the running container
#   ./sandfab.sh down         stop and remove the container (work volume kept)
#   ./sandfab.sh reset        down + delete the work volume (all runs/outputs)
#
# SANDFAB_IMAGE selects the image (e.g. a registry image after `podman pull`).
#
# There is no browser UI in this MVP: the pipeline view is rendered in the
# terminal. `up` starts a keep-alive container; `run` execs into it and runs
# `sandfab run <name>` with an interactive TTY so jobs can prompt and you can
# attach to a job's terminal (Ctrl-A then d to detach).
#
# Filesystem: the container root is writable so jobs can `sudo` and install
# packages; those changes persist for the life of this long-lived container and
# reset on the next build/up. The only PERSISTENT store is the named volume
# sandfab-work mounted at /home/sandfab/work (the engine's HOME). The host is
# protected by rootless podman + --userns=keep-id, not by a read-only rootfs:
# no read-write host bind mounts are added, so the container cannot write host
# files.
set -euo pipefail

NAME=sandfab
VOLUME=sandfab-work
IMAGE=${SANDFAB_IMAGE:-sandfab:latest}

usage() {
    sed -n '2,10p' "$0"
    exit 1
}

build() {
    cd "$(dirname "$0")"
    podman build -t "$IMAGE" .
}

up() {
    podman run -d --name "$NAME" \
        --userns=keep-id:uid=1000,gid=1000 \
        --user 1000:1000 \
        -v "$VOLUME":/home/sandfab/work \
        -e HOME=/home/sandfab/work \
        -e PYTHONDONTWRITEBYTECODE=1 \
        "$IMAGE" >/dev/null
    echo "sandfab is up. Run a pipeline with:"
    echo "  ./sandfab.sh run <name>      (e.g. demo)"
    echo "  ./sandfab.sh list"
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
            echo "run it with:  ./sandfab.sh run ${base%.*}"
        fi
        ;;
    esac
}

run() {
    podman exec -it -w /home/sandfab/work "$NAME" sandfab run "$@"
}

list_pipelines() {
    podman exec -i -w /home/sandfab/work "$NAME" sandfab list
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

cmd="${1:-}"
shift || true
case "$cmd" in
build | up | shell | down | reset) "$cmd" ;;
add) add "$@" ;;
run) run "$@" ;;
list) list_pipelines ;;
*) usage ;;
esac
