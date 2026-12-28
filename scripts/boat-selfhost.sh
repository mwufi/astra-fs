#!/bin/bash
# Run in the two prepared Boat workdirs with a fresh shared DRIFT_STORE.
# A seeds, B builds, A accepts, B verifies. Only the result ID goes to stdout.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
case "${1-}:$#" in
    seed:2|build:3|accept:4|verify:4) ;;
    *) echo "Usage: $0 {seed|build|accept|verify} REVISION [BASE [CANDIDATE_OR_TIP]]" >&2; exit 2 ;;
esac
revision=$2 base=${3-} pin=${4-}
[[ $revision =~ ^[0-9a-f]{40}$ && $(git get-tar-commit-id < source.tar) == "$revision" ]]
for id in "${@:3}"; do [[ $id =~ ^[0-9a-f]{64}$ ]]; done
: "${DRIFT_STORE:?Supply a fresh lab store}"
unset DRIFT_CACHE DRIFT_CACHE_BYTES
work=$(mktemp -d)
pid=
cleanup() {
    if [[ -n $pid ]]; then
        if mountpoint -q "$work/mount"; then fusermount3 -uz "$work/mount" || return 1; fi
        kill "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
mkdir "$work/src" "$work/home"
tar -xf source.tar -C "$work/src"
sha256sum drift > "$work/SHA256SUMS"

check_build() {
    local dir=$1
    [[ -d $dir && ! -L $dir && -f $dir/drift && ! -L $dir/drift && -x $dir/drift ]]
    [[ -f $dir/SHA256SUMS && ! -L $dir/SHA256SUMS ]]
    cmp "$work/SHA256SUMS" "$dir/SHA256SUMS"
    cmp drift "$dir/drift"
    (cd "$dir" && sha256sum -c SHA256SUMS)
}

check_diff() {
    ./drift diff "$base" "$1" --json | python3 -c '
import json, sys
expected = [{"op": "A", "path": p} for p in ("build", "build/SHA256SUMS", "build/drift")]
if json.load(sys.stdin) != expected:
    sys.exit("Expected exactly the reviewed build directory and its two files")
'
}

case "$1" in
seed)
    result=$(./drift --stats push "$work/src" -m "$revision")
    [[ $(./drift head main) == "$result" ]]
    ;;
build)
    [[ $(./drift head main) == "$base" ]]
    archive=blood-0.0.25-linux-x86_64.tar.gz
    digest=0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84
    mkdir "$work/tool" "$work/mount"
    curl -fLsS --retry 2 --max-time 180 --proto '=https' --proto-redir '=https' \
        "https://github.com/anomalyco/blood/releases/download/v0.0.25/$archive" -o "$work/$archive"
    printf '%s  %s\n' "$digest" "$work/$archive" | sha256sum -c -
    tar -xzf "$work/$archive" -C "$work/tool"
    python3 bridges/mount.py --bin ./drift --store "$DRIFT_STORE" \
        mount "$base" "$work/mount" --prefetch-packs --stats &
    pid=$!
    for ((i=0; i<600; i++)); do
        mountpoint -q "$work/mount" && break
        kill -0 "$pid"
        sleep .05
    done
    mountpoint -q "$work/mount"
    diff -qr --no-dereference "$work/src" "$work/mount"
    (
        cd "$work/mount"
        env -i PATH="$work/tool:/usr/bin:/bin" HOME="$work/home" LANG=C.UTF-8 \
            BLOOD_HOME="$work/home/blood" BLOOD_CPU=generic bash -euc '
                blood --version
                blood check
                blood test --release --engine native
                blood build --release -o "$HOME/rebuilt"
            '
    )
    fusermount3 -u "$work/mount"
    wait "$pid"
    pid=
    sha256sum drift "$work/home/rebuilt"
    cmp drift "$work/home/rebuilt"
    cat > "$work/ops.json" <<'JSON'
{"v":1,"ops":[
  {"op":"mkdir","path":"build"},
  {"op":"create","path":"build/drift","mode":493,"source":"home/rebuilt"},
  {"op":"create","path":"build/SHA256SUMS","source":"SHA256SUMS"}
]}
JSON
    ./drift fork "$base" builder-b
    result=$(./drift --stats apply "$work/ops.json" --base "$base" -b builder-b -m "Rebuild $revision")
    ;;
accept)
    [[ $(./drift head main) == "$base" && $(./drift head builder-b) == "$pin" ]]
    printf '{"v":1,"proposals":[{"id":"%s","paths":["build"]}]}\n' "$pin" > "$work/plan"
    ./drift fork "$base" review
    ./drift integrate "$work/plan" -b review --base "$base" --dry-run
    staged=$(./drift integrate "$work/plan" -b review --base "$base")
    check_diff "$staged"
    ./drift checkout "$staged" "$work/staged"
    check_build "$work/staged/build"
    mkdir "$work/src/build"
    cp drift "$work/SHA256SUMS" "$work/src/build/"
    diff -qr --no-dereference "$work/src" "$work/staged"
    ./drift promote "$staged" --base "$base" --dry-run
    result=$(./drift --stats promote "$staged" --base "$base")
    [[ $result == "$staged" && $(./drift head main) == "$result" ]]
    ./drift mirror "$result" "$work/mirror" -b saved
    [[ $(./drift --store "$work/mirror" head saved) == "$result" ]]
    ./drift --store "$work/mirror" checkout saved "$work/restore"
    diff -qr --no-dereference "$work/src" "$work/restore"
    check_build "$work/restore/build"
    env -i PATH=/usr/bin:/bin HOME="$work/home" "$work/restore/build/drift" \
        --store "$work/mirror" verify saved --history
    ;;
verify)
    [[ $(./drift head main) == "$pin" && $(./drift head review) == "$pin" ]]
    ./drift --stats verify "$pin" --history
    check_diff "$pin"
    ./drift checkout "$pin" "$work/readback" --only build
    check_build "$work/readback/build"
    result=$pin
    ;;
esac >&2
[[ $result =~ ^[0-9a-f]{64}$ ]]
printf '%s\n' "$result"
