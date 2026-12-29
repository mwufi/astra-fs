#!/bin/bash
# Exercise packaging without starting the GUI, installing the app or using signing identities.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd -P)"
mkdir -p "$root/test-results"
work="$(mktemp -d "$root/test-results/packaging.XXXXXXXX")"
mount="$work/mounted"
extracted="$(mktemp -d "${TMPDIR:-/tmp}/astra-archive.XXXXXXXX")"
attached=no
cleanup() {
    if [[ "$attached" == yes ]]; then
        hdiutil detach -quiet "$mount" || { echo "Detach $mount before cleanup" >&2; return 1; }
    fi
    rm -rf "$work" "$extracted"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
mkdir -p "$mount" "$work/mac/App" "$work/mac/Packaging" "$work/mac/Playback/Sources"
cp "$root"/mac/Packaging/{Icon.swift,Info.plist} "$work/mac/Packaging/"
cp "$root/mac/build.sh" "$work/mac/"
cp "$root/LICENSE" "$work/"
cd "$work"
cat > mac/App/Probe.swift <<'SWIFT'
import Foundation

@main struct Probe {
    static func main() {
        precondition(Bundle.main.bundleIdentifier == "dev.astrafs.desktop")
        precondition(Bundle.main.url(forResource: "Astra", withExtension: "icns") != nil)
        print(probeMessage)
    }
}
SWIFT
echo 'let probeMessage = "Astra FS fixture"' > mac/Playback/Sources/ProbeMessage.swift
mkdir -p mac/Finder/Sources
echo 'let helperMessage = "Finder fixture"' > mac/Finder/Sources/HelperMessage.swift
echo '@main struct Fixture { static func main() { print(helperMessage) } }' > mac/Finder/Finder.swift
mkdir -p mac/Local mac/Drive scripts/media_lab
cp "$root/mac/Drive/package.sh" mac/Drive/
for module in drive filesystem journal nfs; do echo "fixture = '$module'" > "mac/Drive/$module.py"; done
echo "fixture = 'gateway'" > scripts/astra.py
echo 'do not include' > mac/Drive/test_drive.py
cat > mac/Local/package.sh <<'SH'
set -eu
mkdir -p "$1/reference/driftfs" "$1/bridges"
touch "$1/reference/driftfs/"{mount,journal}.py "$1/bridges/mount.py"
echo 'Workspace fixture' > "$1/manifest"
SH
cat > scripts/media_lab/sample.py <<'PY'
import sys
from pathlib import Path

sample = Path(sys.argv[1])
assert sample.parent.joinpath("manifest").read_text().strip() == "Workspace fixture"
sample.write_bytes(b"Media fixture")
PY

check_bundle() {
    local app="$1"
    # A synced checkout may add FinderInfo to a loose app behind our back.
    # Verify the original distributables strictly on local, non-synced storage.
    shift
    codesign --verify --deep --all-architectures "$@" "$app"
    codesign -dvvv "$app" 2>&1 | grep 'Signature=adhoc'
    [[ "$("$app/Contents/MacOS/AstraFS")" == 'Astra FS fixture' ]]
    cmp "$app/Contents/Resources/LICENSE.txt" LICENSE
    cmp "$app/Contents/Info.plist" mac/Packaging/Info.plist
    local helper="$app/Contents/Helpers/astra-finder"
    local workspace="$app/Contents/Resources/Workspace"
    if [[ "$expect_extras" == yes ]]; then
        codesign --verify --strict --all-architectures "$helper"
        [[ "$("$helper")" == 'Finder fixture' ]]
        for cpu in arm64 x86_64; do xcrun lipo -verify_arch "$cpu" "$helper"; done
        [[ "$(cat "$workspace/Tide.mp4")" == 'Media fixture' ]]
        [[ -f "$workspace/bridges/mount.py" ]]
        [[ ! -e "$workspace/reference/driftfs/mount.py" && ! -e "$workspace/reference/driftfs/journal.py" ]]
        local drive="$app/Contents/Resources/Drive"
        for module in drive filesystem journal nfs; do cmp "$drive/$module.py" "mac/Drive/$module.py"; done
        cmp "$drive/astra.py" scripts/astra.py
        [[ ! -e "$drive/test_drive.py" ]]
    else
        [[ ! -e "$helper" && ! -e "$workspace" ]]
    fi
}

version="$(plutil -extract CFBundleShortVersionString raw mac/Packaging/Info.plist)"
output="Astra test output"
expect_extras=no
mac/build.sh --app-only --output "$output"
check_bundle "$output/Astra FS.app"
[[ "$(find "$output" -maxdepth 1 -name '*.dmg' -print)" == '' ]]
expect_extras=yes
mac/build.sh --universal --with-finder --with-workspace --output "$output" --zip
file="Astra-FS-$version-universal"
(cd "$output" && shasum -a 256 -c "$file.dmg.sha256" "$file.zip.sha256")
for cpu in arm64 x86_64; do
    xcrun lipo -verify_arch "$cpu" "$output/Astra FS.app/Contents/MacOS/AstraFS"
done
check_bundle "$output/Astra FS.app"
ditto -x -k "$output/$file.zip" "$extracted"
check_bundle "$extracted/Astra FS.app" --strict
hdiutil attach -quiet -readonly -noautoopen -nobrowse -mountpoint "$mount" "$output/$file.dmg"
attached=yes
[[ "$(readlink "$mount/Applications")" == /Applications ]]
check_bundle "$mount/Astra FS.app" --strict
hdiutil detach -quiet "$mount"
attached=no

# Ensure failed rebuilds leave the last good build intact and never follow app symlinks.
echo 'invalid Swift' > mac/App/Probe.swift
if mac/build.sh --app-only --output "$output" > failed.log 2>&1; then exit 1; fi
check_bundle "$output/Astra FS.app"
mkdir bad
ln -s "$work/$output/Astra FS.app" 'bad/Astra FS.app'
if mac/build.sh --app-only --output bad > failed.log 2>&1; then exit 1; fi
grep -q 'Refusing to replace' failed.log
[[ -L 'bad/Astra FS.app' ]]
echo "Mac packaging checks passed"
