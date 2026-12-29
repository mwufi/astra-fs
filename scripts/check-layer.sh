#!/bin/sh
# Check the standalone v2 layer and portable sync labs with prebuilt binaries.
set -eu

fail() {
    printf 'check-layer: %s\n' "$1" >&2
    exit 2
}

binary() {
    [ -f "$2" ] && [ -x "$2" ] || fail "set $1 to an executable file"
    case "$2" in
        /*) printf '%s\n' "$2" ;;
        *)  printf '%s/%s\n' "$PWD" "$2" ;;
    esac
}

run() {
    printf '\n==> %s\n' "$1"
    python3 -IB "$@"
}

[ "$#" -eq 0 ] || fail "expected no arguments, configure the suite with environment variables"
[ "$(id -u)" -ne 0 ] || fail "run as an ordinary user"
ASTRA_LAYER_BIN=$(binary ASTRA_LAYER_BIN "${ASTRA_LAYER_BIN:-}")
ASTRA_PACK_BIN=$(binary ASTRA_PACK_BIN "${ASTRA_PACK_BIN:-}")
export ASTRA_LAYER_BIN ASTRA_PACK_BIN
CDPATH= cd "$(dirname "$0")/.."

fuse=${DRIFT_TEST_FUSE:-0}
trace=${ASTRA_TEST_STRACE:-0}
moto=${DRIFT_TEST_MOTO:-0}
case "$fuse:$trace:$moto" in
    [01]:[01]:[01]) ;;
    *) fail "DRIFT_TEST_FUSE, ASTRA_TEST_STRACE and DRIFT_TEST_MOTO accept 0 or 1" ;;
esac
if [ "$fuse" = 1 ] || [ "$trace" = 1 ]; then
    [ "$(uname -s)" = Linux ] || fail "FUSE and strace tests require Linux"
fi
if [ "$fuse" = 1 ]; then
    [ -c /dev/fuse ] && command -v fusermount3 >/dev/null || fail "need /dev/fuse and fusermount3"
    FUSE_LIBRARY_NAME=fuse3 python3 -IB -c 'import mfusepy; assert mfusepy.fuse_version_major == 3'
fi
if [ "$trace" = 1 ]; then
    command -v strace >/dev/null || fail "need strace with syscall injection"
fi
if [ "$moto" = 1 ]; then
    python3 -IB -c 'import boto3; from moto.server import ThreadedMotoServer'
fi

printf 'Layer lab (FUSE=%s strace=%s Moto=%s)\n' "$fuse" "$trace" "$moto"
run labs/layer/test_layer.py "$ASTRA_LAYER_BIN"
run tests/test_layer_client.py
run tests/test_layer_faults.py --strict
run tests/test_layer_group.py
run tests/test_layer_pipeline.py
run labs/layer/identity/test_identity.py
# Callback coverage runs everywhere. DRIFT_TEST_FUSE adds both kernel suites.
run tests/test_layer_mount.py
run tests/test_parallel_layer_mount.py
if [ "$trace" = 1 ]; then
    run labs/layer/test_faults.py "$ASTRA_LAYER_BIN"
    run labs/layer/trace_metadata.py "$ASTRA_LAYER_BIN"
fi

run labs/layer_sync/test_pack.py "$ASTRA_PACK_BIN" "$ASTRA_LAYER_BIN"
for suite in apply publish history tail safe_replay checkpoint coordinator roundtrip; do
    run "labs/layer_sync/test_$suite.py"
done
run tests/test_layer_exchange.py
printf '\nLayer lab passed (FUSE=%s strace=%s Moto=%s)\n' "$fuse" "$trace" "$moto"
