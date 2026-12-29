#!/bin/sh
# Run from the repository root with a trusted commit, before starting a Boat lab.
set -eu
umask 077

if [ "$#" -ne 1 ] || [ "${#1}" -ne 40 ] || ! printf '%s' "$1" | LC_ALL=C grep -Eq '^[0-9a-f]{40}$'; then
    echo 'Usage: sh scripts/check-drive.sh FULL_TRUSTED_COMMIT' >&2
    exit 2
fi
pin=$1
test "$(git rev-parse --verify "$pin^{commit}")" = "$pin"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 1' HUP INT TERM

git archive --format=tar --output="$scratch/source.tar" "$pin"
test "$(git get-tar-commit-id < "$scratch/source.tar")" = "$pin"
mkdir "$scratch/src" "$scratch/home" "$scratch/tmp"
tar -xf "$scratch/source.tar" -C "$scratch/src"
echo "Checking drive behavior on $pin with temporary loopback storage"
(
    cd "$scratch/src"
    base=$(cd .. && pwd -P)
    for suite in \
        mac/Drive/test_rename_recovery.py \
        mac/Drive/test_eject_recovery.py \
        mac/Local/test_restart.py \
        mac/Drive/test_read_snapshot.py \
        mac/Drive/test_worker.py \
        mac/Drive/test_rpc_order.py \
        mac/Drive/test_nfs_replay.py \
        mac/Drive/test_filesystem.py \
        tests/test_astra_gateway.py \
        tests/test_astra_sync.py \
        tests/test_lab.py
    do
        echo "$suite"
        if ! env -i PATH="$PATH" HOME="$base/home" TMPDIR="$base/tmp" \
            NO_PROXY=127.0.0.1,localhost python3 -IB "$suite" > "$base/result" 2>&1
        then
            tail -n 70 "$base/result" >&2
            exit 1
        fi
        grep -E '^Ran [1-9][0-9]* tests? ' "$base/result"
        grep -E '^OK( |$)' "$base/result"
    done
)
echo "Local drive checks passed for $pin"
