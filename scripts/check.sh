#!/bin/sh
# Execute from the repository root. No cloud account or kernel mount.
set -eu
DRIFT_BIN="${DRIFT_BIN:-$PWD/drift}"
if [ ! -x "$DRIFT_BIN" ]; then
    echo "Build the CLI first with blood build --release -o drift" >&2
    exit 1
fi
export DRIFT_BIN
unset DRIFT_STORE DRIFT_CACHE
sh scripts/demo.sh
python3 tests/compat.py
python3 -m unittest -v bridges.test_mount
if [ "${DRIFT_TEST_MOTO:-0}" = 1 ]; then
    if [ "${DRIFT_TEST_FUSE:-0}" = 1 ]; then
        python3 store/s3_test.py "$DRIFT_BIN" --mount
    else
        python3 store/s3_test.py "$DRIFT_BIN"
    fi
fi
if [ "${DRIFT_TEST_FUSE:-0}" = 1 ]; then
    python3 tests/live_mount.py "$DRIFT_BIN"
fi
