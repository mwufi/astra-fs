#!/bin/bash
# Copy only the gateway's required Python modules into the app's staging area.
set -euo pipefail
set -C
if [[ $# -ne 1 || -z "$1" ]]; then
    echo 'Usage: mac/Local/package.sh DEST' >&2
    exit 2
fi
dest="$1"
while [[ "$dest" == */ && "$dest" != / ]]; do dest="${dest%/}"; done
[[ "$dest" == /* ]] || dest="$PWD/$dest"
[[ ! -L "$dest" ]] || { echo 'Workspace destination is a symlink' >&2; exit 1; }
mkdir -p "$dest"
shopt -s dotglob nullglob
contents=("$dest"/*)
((${#contents[@]} == 0)) || { echo 'Workspace destination must be empty' >&2; exit 1; }
cd "$(dirname "$0")/../.."
for source in \
    mac/Local/{local,offline}.py \
    scripts/{astra,astra_auth,astra_gateway,astra_sync,astra_video}.py \
    bridges/mount.py \
    bridges/cloud/{__init__,http,origin,staging}.py \
    reference/driftfs/{__init__,cache,chunk,journal,layout,mount,repo,snapshot,store}.py \
    store/s3_bridge.py
do
    [[ -f "$source" && ! -L "$source" ]] || { echo 'Expected a regular module' >&2; exit 1; }
    target="$dest/${source#mac/Local/}"
    mkdir -p "$(dirname "$target")"
    cat "$source" > "$target"
done
# Pin imports to these local packages, even if a host Python has a package
# with the same top-level name. Copying bytes also avoids source xattrs.
for module in scripts bridges reference store; do
    : > "$dest/$module/__init__.py"
done
