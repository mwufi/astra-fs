#!/bin/bash
# Run inside a fresh x86-64 Ubuntu 24.04 VM as an ordinary user.
# No Boat API key, AWS credential, account creation, or cloud writes.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
if [[ $(uname -sm) != 'Linux x86_64' || $(id -u) == 0 ]]; then
    echo "Use an unprivileged user in an x86-64 Linux guest." >&2
    exit 1
fi
if [[ ! -c /dev/fuse || ! -r /dev/fuse || ! -w /dev/fuse ]]; then
    echo "No usable /dev/fuse. Check the guest kernel and access to the FUSE device." >&2
    exit 1
fi
python3 - <<'PY'
import os
fd = os.open("/dev/fuse", os.O_RDWR)
os.close(fd)
print("FUSE device opened. A real mount will be tested next.")
PY
if [[ ${1:-} == --probe ]]; then exit 0; fi
if [[ $# != 0 ]]; then echo "Usage: bash scripts/boat-test.sh [--probe]" >&2; exit 2; fi

# Use a fresh guest only. Keep system installation separate from repository code.
for tool in cc clang curl sha256sum tar fusermount3 timeout git; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See docs/TEST-LAB.md." >&2; exit 1; }
done
unset DRIFT_BIN DRIFT_CACHE DRIFT_CACHE_BYTES DRIFT_STORE DRIFT_S3_BRIDGE DRIFT_S3_TIMEOUT PYTHONPATH
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
archive=blood-0.0.25-linux-x86_64.tar.gz
digest=0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84
mkdir "$tmp/tool"
curl -fLsS --retry 2 --max-time 180 --proto '=https' --proto-redir '=https' \
    "https://github.com/anomalyco/blood/releases/download/v0.0.25/$archive" -o "$tmp/$archive"
printf '%s  %s\n' "$digest" "$tmp/$archive" | sha256sum -c -
tar -xzf "$tmp/$archive" -C "$tmp/tool"
export PATH="$tmp/tool:$PATH" BLOOD_HOME="$tmp/blood-home"
python3 -m venv "$tmp/venv"
source "$tmp/venv/bin/activate"
python3 -m pip install --disable-pip-version-check --quiet \
    'mfusepy==3.2.0' 'boto3==1.45.8' 'moto[server]==5.2.7' -r bridges/requirements-mcp.txt
if [[ -d .git || -f .git ]]; then
    git rev-parse HEAD
elif [[ ${ASTRA_TEST_REVISION:-} =~ ^[a-f0-9]{40}$ ]]; then
    echo "$ASTRA_TEST_REVISION"
else
    echo "Expected a checkout or a verified archive from scripts/boat-lab.py" >&2
    exit 1
fi
uname -srm
blood --version
clang --version
python3 --version
blood check
blood test --release --engine native
BLOOD_CPU=generic blood build --release -o drift
export DRIFT_BIN="$PWD/drift"
sha256sum "$DRIFT_BIN"
DRIFT_TEST_MOTO=1 DRIFT_TEST_FUSE=1 DRIFT_TEST_DISK=1 DRIFT_TEST_MCP=1 \
    timeout -k 20s 15m sh scripts/check.sh
if [[ ${ASTRA_EXTENDED:-0} == 1 ]]; then
    echo "Extended checks"
    blood lint --dead
    for mode in --asan --ubsan --guard; do
        timeout -k 10s 4m blood test --release --engine native "$mode"
    done
    timeout -k 15s 4m python3 tests/live_randomized.py "$DRIFT_BIN" --steps 10000 --seed 4531
fi
timeout -k 10s 5m python3 scripts/build_fixture.py "$DRIFT_BIN" > "$tmp/result.json"
python3 - "$tmp/result.json" <<'PY'
import json, sys
with open(sys.argv[1]) as f:
    report = json.load(f)
print("Median local checkout in ms", report["median_checkout_ms"])
print("Objects in the test snapshot", report["objects"])
PY
mkdir -p test-results
out=$(mktemp test-results/benchmark-XXXXXXXX.json)
cp "$tmp/result.json" "$out"
echo "Success. Save $out before stopping the VM."
