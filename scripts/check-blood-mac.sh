#!/bin/bash
# Build the tracked engine sources in a private directory on Apple Silicon.
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin

usage() {
    echo 'Usage: scripts/check-blood-mac.sh [--archive FILE] [--strict] [--emit-binary NEW_FILE]'
    echo 'Downloads the pinned release unless given a local archive.'
    echo 'Use --strict to fail on known filesystem limitations too.'
}
fail() { echo "$*" >&2; exit 1; }

archive=
emit=
strict=no
while (( $# )); do
    case "$1" in
        --archive)
            [[ -n ${2:-} && -f $2 ]] || fail 'Expected a release archive file'
            archive=$2
            shift ;;
        --strict) strict=yes ;;
        --emit-binary)
            [[ -n ${2:-} && ! -e $2 && ! -L $2 && -d $(dirname "$2") ]] ||
                fail 'Expected a new file in an existing directory'
            emit=$(cd "$(dirname "$2")" && pwd -P)/$(basename "$2")
            shift ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done

[[ $(uname -sm) == 'Darwin arm64' ]] || fail 'Run natively on an Apple Silicon Mac'
[[ $(sw_vers -productVersion | cut -d. -f1) -ge 15 ]] || fail 'Blood requires macOS 15 or newer'
root=$(cd "$(dirname "$0")/.." && pwd -P)
work=$(mktemp -d /private/tmp/astra-blood-mac.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' HUP INT TERM
mkdir "$work"/{src,home,tmp,tool}

isolated() {
    env -i PATH="$PATH" HOME="$work/home" TMPDIR="$work/tmp/" LANG=C \
        CLANG_MODULE_CACHE_PATH="$work/home/clang" BLOOD_HOME="$work/home/blood" \
        BLOOD_CACHE_DIR="$work/cache" BLOOD_TOOLCHAIN=local BLOOD_DAEMON=0 BLOOD_CPU=generic "$@"
}

echo "macOS $(sw_vers -productVersion) arm64"
printf 'macOS SDK '
isolated xcrun --sdk macosx --show-sdk-version
isolated xcrun clang --version
(
    cd "$root"
    isolated git ls-files -z -- '*.blood' scripts/demo.sh |
        isolated tar -cf - --null -T - | isolated tar -xf - -C "$work/src"
)
version=0.0.25
pin=$(awk -F '"' '/^[[:space:]]*toolchain:/ {print $2}' "$work/src/package.blood")
[[ $pin == "$version" ]] || fail "Expected Blood $version in package.blood, found '$pin'"

# SHA-256 of the attested macOS arm64 asset, independent of the download.
digest=d480f13c805a11a829297fd5dcc9cb0cef71fbcbbacae87725dd3edaabdbe566
asset=blood-$version-macos-arm64.tar.gz
bytes=136220119
if [[ -n $archive ]]; then
    # Check and extract the same private copy, even if the original changes.
    head -c "$((bytes + 1))" < "$archive" > "$work/$asset"
else
    isolated curl -qfsSL --proto '=https' --proto-redir '=https' --max-time 180 \
        --max-filesize "$bytes" --retry 2 -o "$work/$asset" \
        "https://github.com/anomalyco/blood/releases/download/v$version/$asset"
fi
cd "$work"
printf '%s  %s\n' "$digest" "$asset" | isolated shasum -a 256 -c -
isolated tar -xzf "$asset" -C tool
for tool in tool/blood tool/blood-dev; do
    isolated codesign --verify --strict "$tool"
    isolated xcrun lipo -verify_arch arm64 "$tool"
done

cd "$work/src"
blood() { isolated "$work/tool/blood" "$@"; }
compiler=$(blood --version)
echo "$compiler"
[[ $compiler == "blood $version "* ]] || fail 'Unexpected compiler version'
blood check
blood test --release --engine native | tee "$work/tests"
grep -Eq '^ok .*executed=[1-9][0-9]* .*failed=0 skipped=0 refused=0$' "$work/tests" ||
    fail 'Expected a complete native test run'
blood build --release --target macos-arm64 -o drift
isolated codesign --verify --strict drift
isolated xcrun lipo -verify_arch arm64 drift
isolated file drift
isolated xcrun vtool -show-build drift
isolated xcrun otool -L drift
isolated ./drift --version
isolated DRIFT_BIN="$PWD/drift" sh scripts/demo.sh

# Only the specific, observed platform failures count as known limitations.
gaps=0
limited() { echo "LIMIT  $*" >&2; gaps=$((gaps + 1)); }
expect_error() {
    if [[ $1 != 1 ]] || ! grep -Eq "$2" "$work/error"; then
        cat "$work/error" >&2
        fail "Unexpected drift result (exit $1)"
    fi
}
drift() { isolated DRIFT_STORE="$work/store" "$work/src/drift" "$@"; }
cd "$work"
part=$(printf '%0225d' 0)
deep=$part/$part/$part/$part
mkdir -p "input/$deep"
echo original > input/file
echo nested > "input/$deep/file"
base=$(drift push "$work/input")
drift verify "$base"

if alias_id=$(drift head MAIN 2>error); then
    [[ $alias_id == "$base" ]] || fail 'Unexpected MAIN head'
    limited 'MAIN and main resolve to the same branch on this volume'
else
    expect_error "$?" 'no such branch: MAIN$'
fi

mkdir payloads
echo changed > payloads/new
cat > ops.json <<'JSON'
{"v":1,"ops":[
  {"op":"replace","path":"file","source":"payloads/new"},
  {"op":"mkdir","path":"links"},
  {"op":"symlink","path":"links/current","target":"../file"}
]}
JSON
tip=$(drift apply "$work/ops.json" --base "$base")
[[ $(drift head main) == "$tip" ]] || fail 'Incorrect apply head'
drift checkout "$tip" "$work/applied" --only file --only links/current
[[ $(readlink applied/links/current) == ../file ]] || fail 'Incorrect apply symlink'
cmp payloads/new applied/links/current

drift prefetch "$base" --cache "$work/disk"
drift --stats cat "$base" file --cache "$work/disk" > fetched 2>stats
cmp input/file fetched
cat stats
if drift cache --cache "$work/disk" 2>error; then
    grep -q '"gets":0,' stats || fail 'Prefetched read still needed the origin'
else
    expect_error "$?" 'No such file or directory /proc/self/fd/[0-9]+/\.$'
    limited 'cache requires /proc/self/fd even though prefetch and cat succeeded'
fi

# The same nested file fits under the input prefix but exceeds Darwin PATH_MAX here.
dest="$work/$part"
if drift checkout "$base" "$dest" 2>error; then
    (cd "$dest" && cmp "$work/input/$deep/file" "$deep/file")
else
    expect_error "$?" 'File name too long'
    [[ ! -e $dest && ! -L $dest ]] || fail 'Failed checkout left a partial tree'
    limited 'checkout cannot restore this path beyond 1023 bytes'
fi
echo "Native arm64 build, Blood tests and demo passed. Filesystem limitations observed: $gaps"
[[ $strict != yes || $gaps == 0 ]] || fail 'Strict filesystem checks failed'
if [[ -n $emit ]]; then
    (set -C; cat "$work/src/drift" > "$emit")
    chmod 755 "$emit"
    isolated codesign --verify --strict "$emit"
    isolated xcrun lipo -verify_arch arm64 "$emit"
fi
