#!/bin/sh
# Use a private 2 MiB mount namespace. Never fill the host filesystem.
set -eu
binary=$(realpath "${DRIFT_BIN:-./drift}")
scratch=$(mktemp -d)
trap 'rmdir "$scratch"' EXIT
export DRIFT_BIN="$binary"
unshare --user --map-root-user --mount sh -eu -s -- "$scratch" <<'INNER'
mount -t tmpfs -o size=2m,mode=0700 tmpfs "$1"
trap 'umount "$1"' EXIT
unset DRIFT_CACHE
export DRIFT_STORE="$1/store"
mkdir "$1/src"
printf 'first' > "$1/src/key"
base=$("$DRIFT_BIN" push "$1/src")
# Reserve the space after publishing. Require an actual out-of-space error.
mkdir "$1/cache"
if LC_ALL=C dd if=/dev/zero of="$1/fill" bs=65536 count=40 2>&1 | grep -q 'No space left'; then
    printf 'other' > "$1/src/key"
    if "$DRIFT_BIN" replace key "$1/src/key" --base "$base"; then
        echo "unexpected publication on a full filesystem" >&2
        exit 1
    fi
else
    echo "scratch volume did not fill as expected" >&2
    exit 1
fi
test "$("$DRIFT_BIN" head main)" = "$base"
test "$("$DRIFT_BIN" cat main key)" = first
test "$("$DRIFT_BIN" --cache "$1/cache" cat main key)" = first
"$DRIFT_BIN" verify "$base"
rm "$1/fill"
after=$("$DRIFT_BIN" replace key "$1/src/key" --base "$base")
test "$("$DRIFT_BIN" cat main key)" = other
"$DRIFT_BIN" verify "$after"
echo "ENOSPC preserved the acknowledged head. Retry succeeded."
INNER
