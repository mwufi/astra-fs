#!/bin/bash
# Inside the controller's disposable Boat guest only. Keep long-lived secrets off this VM.
set -euo pipefail
umask 077
test "$(uname -sm)" = "Linux x86_64"
test "$(id -u)" != 0
[[ "$PWD" =~ ^/home/user/astra-[0-9a-f]{16}$ ]]
private="/dev/shm/$(basename "$PWD")"
store=s3://astra-lab/media
endpoint=http://127.0.0.1:18787
gateway=versitygw_v1.12.0_Linux_x86_64
case "$1" in
prepare)
    test -f source.tar
    mkdir "$private" data test-results
    test "$(df -PB1 . | tail -1 | awk '{print $4}')" -ge 10000000000
    sudo apt-get update -q
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -yq --no-install-recommends \
        ca-certificates curl ffmpeg python3-venv build-essential clang git
    python3 -m venv .venv
    .venv/bin/python3 -m pip install -q --disable-pip-version-check boto3==1.45.8
    curl -fsSL --retry 2 --max-time 120 --proto '=https' --proto-redir '=https' \
        "https://github.com/versity/versitygw/releases/download/v1.12.0/$gateway.tar.gz" -o s3.tgz
    echo "15b44981a0e50e3c96eaa44c416b396a12122fe3f625e71f2db1c26cf36d508e  s3.tgz" | sha256sum -c -
    tar xzf s3.tgz
    curl -fsSL --retry 2 --max-time 180 --proto '=https' --proto-redir '=https' \
        https://github.com/anomalyco/blood/releases/download/v0.0.25/blood-0.0.25-linux-x86_64.tar.gz -o blood.tgz
    echo "0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84  blood.tgz" | sha256sum -c -
    # Blood discovers every *.blood file below the working directory.
    tools=$(mktemp -d)
    trap 'rm -rf -- "$tools"' EXIT
    tar xzf blood.tgz -C "$tools"
    export PATH="$tools:$PATH" BLOOD_HOME="$tools/home" BLOOD_CPU=generic
    blood --version
    blood check
    blood test --release --engine native
    blood build --release -o drift
    sha256sum drift
    DRIFT_BIN="$PWD/drift" python3 tests/test_astra_video.py
    python3 scripts/astra_auth.py init --auth-file "$private/clients" --output-dir "$private/tokens" --expires-in 3600
    python3 scripts/astra_auth.py add --auth-file "$private/clients" --output-dir "$private/tokens" \
        --branch media --subtree Movies --allow-fork --name renderer --expires-in 3600
    for role in desktop editor; do
        python3 scripts/astra_auth.py add --auth-file "$private/clients" --output-dir "$private/tokens" \
            --branch handoff --subtree Movies --allow-fork --name "$role" --expires-in 3600
    done
    python3 -c 'import secrets; print("export AWS_SECRET_ACCESS_KEY=" + secrets.token_hex(32))' > "$private/sdk"
    cat >> "$private/sdk" <<'ENV'
export AWS_ACCESS_KEY_ID=astra-lab AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:19090 NO_PROXY=127.0.0.1
export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
ENV
    ;;
storage)
    source "$private/sdk"
    export ROOT_ACCESS_KEY_ID=$AWS_ACCESS_KEY_ID ROOT_SECRET_ACCESS_KEY=$AWS_SECRET_ACCESS_KEY
    exec "$gateway/versitygw" -p 127.0.0.1:19090 --max-connections 32 --max-requests 64 \
        --ingress-bandwidth-limit 50MiB --egress-bandwidth-limit 50MiB posix "$PWD/data" \
        >test-results/versity.log 2>&1
    ;;
create)
    source "$private/sdk"
    curl -sS --retry 20 --retry-delay 1 --retry-connrefused --max-time 5 -o /dev/null "$AWS_ENDPOINT_URL_S3"
    .venv/bin/python3 -c 'import boto3; boto3.client("s3").create_bucket(Bucket="astra-lab")'
    ;;
writer|reader|live)
    source "$private/sdk"
    source .venv/bin/activate
    echo "$$" > "$private/$1.pid"
    exec python3 scripts/astra_gateway.py --bin "$PWD/drift" --store "$store" --trace --init \
        --state "$PWD/staging" --auth-file "$private/clients" --port 18787 \
        >"test-results/$1.json" 2>"test-results/$1.log"
    ;;
stop-writer|stop-reader|stop-live)
    role=$(echo "$1" | cut -d- -f2)
    pid=$(cat "$private/$role.pid")
    grep -aq 'scripts/astra_gateway.py' "/proc/$pid/cmdline"
    kill -TERM "$pid"
    for _ in {1..100}; do if ! kill -0 "$pid" 2>/dev/null; then exit 0; fi; sleep 0.25; done
    echo 'Gateway did not stop' >&2
    exit 1
    ;;
render)
    # This process gets a per-branch capability and no S3 credentials.
    test -z "$(printenv AWS_SECRET_ACCESS_KEY || true)"
    export ASTRA_TOKEN_FILE="$private/tokens/renderer.token" ASTRA_URL="$endpoint"
    curl -fsS --retry 20 --retry-delay 1 --retry-connrefused --max-time 5 -o /dev/null "$endpoint/healthz"
    python3 scripts/media_lab/generate.py source/Tide.mp4 --mib "$2" --manifest test-results/source.json
    python3 scripts/media_lab/verify.py test-results/source.json source/Tide.mp4 --hash
    base=$(python3 scripts/astra.py head main)
    python3 scripts/astra.py fork media --base "$base"
    export ASTRA_BRANCH=media
    python3 scripts/astra.py clone sparse
    test ! -e sparse/Movies/Tide.mp4
    pin=$(python3 scripts/astra.py push source/Tide.mp4 Movies/Tide.mp4 --base "$base" -m 'Render Tide')
    test "$pin" = "$(python3 scripts/astra.py head)"
    test "$base" = "$(python3 scripts/astra.py head main)"
    test "$pin" = "$(python3 scripts/astra.py push source/Tide.mp4 Movies/Tide.mp4 --base "$base" -m 'Render Tide')"
    python3 scripts/astra.py meter > test-results/upload.json
    printf '%s\n' "$pin" > test-results/pin
    echo "Verified independent main and media tips and an idempotent push"
    # Reuse the original receipt when adding a bandwidth-efficient viewing copy.
    preview=$(python3 scripts/astra_video.py source/Tide.mp4 Movies/Tide.mp4 --base "$base" -m 'Render Tide')
    test "$preview" = "$(python3 scripts/astra.py head)"
    test "$base" = "$(python3 scripts/astra.py head main)"
    python3 scripts/astra.py ls Movies --ref "$preview" > test-results/tree.json
    seconds=$(python3 -c 'import json; print(next(s["seconds"] for s in json.load(open("test-results/source.json"))["samples"] if s["name"] == "middle"))')
    python3 scripts/astra.py link Movies/Tide.mp4 --at "$seconds" --ref "$preview" > test-results/location
    python3 scripts/astra.py meter > test-results/pair-upload.json
    printf '%s\n' "$preview" > test-results/preview-pin
    echo "Published a seekable companion and preserved the original"
    ;;
fork-drive|check-patch|sync-agent|sync-reply|sync-deletion)
    test -z "$(printenv AWS_SECRET_ACCESS_KEY || true)"
    export ASTRA_TOKEN_FILE="$private/tokens/editor.token" ASTRA_URL="$endpoint" ASTRA_BRANCH=handoff
    sync_agent() {
        python3 -IB scripts/astra_sync.py "$PWD/agent" --branch handoff --subtree Movies \
            --state-dir "$PWD/sync-state" --max-file-bytes 4096 --once
        test ! -e agent/Tide.mp4
    }
    case "$1" in
    fork-drive)
        python3 -IB scripts/astra.py fork handoff --base "$(cat test-results/preview-pin)"
        sync_agent
        ;;
    check-patch)
        bytes=$(wc -c <source/Tide.mp4)
        test "$(python3 -IB scripts/astra.py get Movies/Tide.mp4 --offset "$((bytes - 64))" \
            --length 12 --max-bytes 12)" = 'ASTRA-DRIVE!'
        ;;
    sync-agent)
        sync_agent
        test "$(cat agent/Notes/draft.txt)" = 'from mac'
        printf 'from boat\n' > agent/Notes/draft.txt
        sync_agent
        mv agent/Notes/{draft,review}.txt
        sync_agent
        ;;
    sync-reply)
        base=$(python3 -IB scripts/astra.py head handoff)
        sync_agent
        test ! -e agent/Notes/review.txt
        test "$(cat agent/Notes/reply.txt)" = 'from provider'
        printf 'accepted\n' > test-results/response.txt
        python3 -IB scripts/astra.py push test-results/response.txt Movies/Notes/finished.txt \
            --move-from Movies/Notes/reply.txt --base "$base" -m 'Accept Finder reply'
        sync_agent
        test ! -e agent/Notes/reply.txt
        test "$(cat agent/Notes/finished.txt)" = 'accepted'
        ;;
    sync-deletion)
        sync_agent
        test ! -e agent/Notes
        test "$(python3 -IB scripts/astra.py head media)" = "$(cat test-results/preview-pin)"
        ;;
    esac
    ;;
verify-drive)
    source "$private/sdk"
    source .venv/bin/activate
    export DRIFT_S3_BRIDGE="$PWD/store/s3_bridge.py" DRIFT_STORE="$store"
    pin=$(./drift head handoff)
    ./drift verify "$pin" --history
    ./drift cat "$pin" Movies/Tide.mp4 | sha256sum >test-results/roundtrip.sha256
    printf '%s\n' "$pin" >test-results/roundtrip-pin
    ;;
verify)
    source "$private/sdk"
    source .venv/bin/activate
    export DRIFT_S3_BRIDGE="$PWD/store/s3_bridge.py" DRIFT_STORE="$store"
    pin=$(cat test-results/preview-pin)
    test "$pin" = "$(./drift head media)"
    ./drift verify "$pin" --history
    ./drift checkout "$pin" recovered --only Movies/Tide.mp4
    cmp recovered/Movies/Tide.mp4 source/Tide.mp4
    sha256sum recovered/Movies/Tide.mp4 > test-results/recovered.sha256
    ;;
recover)
    # Verify a complete, independent copy of both branch histories. The
    # restoration process and its native reader have no S3 settings.
    size=$(stat -c%s source/Tide.mp4)
    test "$(df -PB1 . | tail -1 | awk '{print $4}')" -ge "$((2 * size + 1000000000))"
    (
        source "$private/sdk"
        .venv/bin/python3 scripts/astra_backup.py create --store "$store" backup --bin ./drift \
            >test-results/backup.json
    )
    digest=$(python3 -c 'import json; print(json.load(open("test-results/backup.json"))["manifest_sha256"])')
    env -i PATH=/usr/bin:/bin /usr/bin/python3 scripts/astra_backup.py restore backup restored \
        --bin ./drift --expect "$digest" >test-results/restore.json
    test "$(env -i ./drift --store restored head media)" = "$(cat test-results/preview-pin)"
    env -i ./drift --store restored cat media Movies/Tide.mp4 | sha256sum > test-results/offline.sha256
    echo "Audited and restored both branches, then streamed the original with an empty environment"
    ;;
*) exit 2 ;;
esac
