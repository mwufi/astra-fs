#!/bin/bash
# Include only the private mount helper and the shared gateway client.
set -euo pipefail
set -C
[[ $# == 1 && -n "$1" && ! -L "$1" && ! -e "$1" ]] || exit 2
dest="$1"
[[ "$dest" == /* ]] || dest="$PWD/$dest"
mkdir -p "$dest"
cd "$(dirname "$0")/../.."
for source in mac/Drive/{drive,filesystem,journal,nfs}.py scripts/astra.py; do
    [[ -f "$source" && ! -L "$source" ]] || exit 1
    cat "$source" > "$dest/$(basename "$source")"
done
