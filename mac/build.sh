#!/bin/bash
# Local builds use an ad hoc signature. No Apple account, install or upload.
set -euo pipefail

usage() {
    echo 'Usage: mac/build.sh [--output DIR] [--universal] [--with-finder] [--with-workspace] [--with-r2] [--with-blood] [--app-only | --zip]'
    echo 'The default build produces an app, a read-only disk image and a SHA-256 file.'
    echo 'Use --with-finder to bundle the live Finder drive.'
    echo 'Use --with-workspace to include a local workspace and the generated sample video.'
    echo 'Use --with-r2 to include the workspace, private R2 helper and bundled Python S3 SDK.'
    echo 'Use --with-blood to include the verified native engine on Apple Silicon with macOS 15 or newer.'
    echo 'Set ASTRA_SERVICE_ORIGIN to the exact HTTPS workers.dev sign-in origin to enable accounts.'
    echo 'Use --zip to add an app archive or --app-only to skip all packaging.'
}

fail() {
    printf 'Build failed: %s\n' "$*" >&2
    exit 1
}

root="$(cd "$(dirname "$0")/.." && pwd -P)"
output="$root/test-results/mac"
mode=dmg
finder=no
workspace=no
r2=no
blood=no
arch="$(uname -m)"
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --output)
            [[ -n "${2:-}" && "$2" != -* ]] || fail 'Expected a directory after --output'
            output="$2"
            shift ;;
        --universal) arch=universal ;;
        --with-finder) finder=yes ;;
        --with-workspace) workspace=yes ;;
        --with-r2) workspace=yes; r2=yes ;;
        --with-blood) workspace=yes; blood=yes ;;
        --app-only|--zip)
            [[ "$mode" == dmg ]] || fail 'Choose either --app-only or --zip'
            mode="${1#--}" ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done
case "$arch" in
    arm64|x86_64) targets=("$arch") ;;
    universal) targets=(arm64 x86_64) ;;
    *) fail "Unsupported build host $arch" ;;
esac
[[ "$(uname -s)" == Darwin ]] || fail 'A macOS build host is required'
if [[ "$blood" == yes && "$arch" != arm64 ]]; then
    fail 'Blood builds currently require a native Apple Silicon target'
fi
[[ "$output" == /* ]] || output="$PWD/$output"
mkdir -p "$output"
output="$(cd "$output" && pwd -P)"
cd "$root"
shopt -s nullglob
sources=(mac/App/*.swift)
playback=(mac/Playback/Sources/*.swift)
((${#sources[@]})) || fail 'Missing mac/App/*.swift'
((${#playback[@]})) || fail 'Missing mac/Playback/Sources/*.swift'
if [[ "$finder" == yes ]]; then
    helper_sources=(mac/Finder/Sources/*.swift)
    ((${#helper_sources[@]})) && [[ -f mac/Finder/Finder.swift ]] ||
        fail 'Missing mac/Finder helper sources'
fi
if [[ "$workspace" == yes ]]; then
    [[ -f mac/Local/package.sh && -f scripts/media_lab/sample.py ]] ||
        fail 'Missing workspace packaging script or sample video generator'
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
        fail 'Building the local workspace requires Python 3.10 or newer'
fi

info=mac/Packaging/Info.plist
plutil -lint "$info"
version="$(plutil -extract CFBundleShortVersionString raw "$info")"
build="$(plutil -extract CFBundleVersion raw "$info")"
[[ "$build" =~ ^[1-9][0-9]*$ ]] || fail 'Expected a positive app build number'
minimum="$(plutil -extract LSMinimumSystemVersion raw "$info")"
binary="$(plutil -extract CFBundleExecutable raw "$info")"
bundle="$(plutil -extract CFBundleIdentifier raw "$info")"
name="$(plutil -extract CFBundleName raw "$info").app"
[[ "$name" == 'Astra FS.app' && "$binary" == AstraFS && "$version" =~ ^[0-9]+(\.[0-9]+){2}$ ]] ||
    fail 'Unexpected package metadata'
dest="$output/$name"
if [[ -e "$dest" || -L "$dest" ]]; then
    [[ ! -L "$dest" && -d "$dest" &&
        "$(plutil -extract CFBundleIdentifier raw "$dest/Contents/Info.plist" 2>/dev/null)" == "$bundle" ]] ||
        fail "Refusing to replace an unrelated item at $dest"
fi

# File Provider can put Finder metadata on a new .app inside a synced checkout.
# Assemble and sign in the local temporary directory before copying the result.
work="$(mktemp -d "${TMPDIR:-/tmp}/astra-build.XXXXXXXX")"
cleanup() {
    if [[ -d "$work/previous.app" && ! -e "$dest" ]]; then
        mv "$work/previous.app" "$dest" || return
    fi
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
app="$work/volume/$name"
resources="$app/Contents/Resources"
exe="$app/Contents/MacOS/$binary"
mkdir -p "$resources" "$app/Contents/MacOS"
cat "$info" > "$app/Contents/Info.plist"
if [[ -n "${ASTRA_SERVICE_ORIGIN:-}" ]]; then
    label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
    origin_pattern="^https://${label}[.]${label}[.]workers[.]dev$"
    [[ "$ASTRA_SERVICE_ORIGIN" =~ $origin_pattern ]] || fail 'Invalid Astra sign-in origin'
    plutil -insert AstraServiceOrigin -string "$ASTRA_SERVICE_ORIGIN" "$app/Contents/Info.plist"
fi
if [[ "$blood" == yes ]]; then
    minimum=15.0
    plutil -replace LSMinimumSystemVersion -string "$minimum" "$app/Contents/Info.plist"
fi
cat LICENSE > "$resources/LICENSE.txt"
xcrun --sdk macosx swift -swift-version 5 mac/Packaging/Icon.swift "$work/Astra.iconset"
iconutil -c icns "$work/Astra.iconset" -o "$resources/Astra.icns"
if [[ "$workspace" == yes ]]; then
    if [[ "$r2" == yes ]]; then
        bash mac/Local/package.sh "$resources/Workspace" --with-r2
    else
        bash mac/Local/package.sh "$resources/Workspace"
    fi
    [[ -d "$resources/Workspace" && ! -L "$resources/Workspace" ]] ||
        fail 'Missing workspace directory'
    # The gateway uses the shared reader in bridges/mount.py. Only Linux
    # mount and recovery commands need the reference overlay and spool.
    rm -f "$resources/Workspace/reference/driftfs/"{mount,journal}.py
    python3 scripts/media_lab/sample.py "$resources/Workspace/Tide.mp4"
    [[ -s "$resources/Workspace/Tide.mp4" ]] || fail 'Missing sample video'
fi
if [[ "$blood" == yes ]]; then
    mkdir -p "$app/Contents/Helpers"
    native="$app/Contents/Helpers/drift"
    args=(--emit-binary "$native")
    if [[ -n "${ASTRA_BLOOD_ARCHIVE:-}" ]]; then args+=(--archive "$ASTRA_BLOOD_ARCHIVE"); fi
    bash scripts/check-blood-mac.sh "${args[@]}"
    codesign --force --sign - --options runtime --timestamp=none --identifier "$bundle.blood" "$native"
    codesign --verify --strict "$native"
    reported="$(/usr/bin/env -i "$native" --version)"
    [[ "$reported" == "Astra FS $version (drift, storage v1)" ]] ||
        fail 'Bundled drift version does not match the app'
    printf 'drift\n' > "$resources/Workspace/blood-engine"
fi

sdk="$(xcrun --sdk macosx --show-sdk-path)"
compile_target() {
    local module="$1" language="$2" executable="$3" cpu
    local -a slices=()
    shift 3
    for cpu in "${targets[@]}"; do
        echo "Compiling $module $version for $cpu on macOS $minimum or newer"
        xcrun --sdk macosx swiftc -swift-version "$language" -parse-as-library -O \
            -module-name "$module" -sdk "$sdk" -target "$cpu-apple-macosx$minimum" \
            -file-prefix-map "$root=." "$@" -o "$work/$module-$cpu"
        slices+=("$work/$module-$cpu")
    done
    if [[ "$arch" == universal ]]; then
        xcrun lipo -create "${slices[@]}" -output "$executable"
    else
        mv "${slices[0]}" "$executable"
    fi
    for cpu in "${targets[@]}"; do
        xcrun lipo -verify_arch "$cpu" "$executable"
    done
}

compile_target AstraDesktop 5 "$exe" "${sources[@]}" "${playback[@]}"
if [[ "$r2" == yes ]]; then
    grant="$app/Contents/Helpers/astra-grant"
    mkdir -p "$app/Contents/Helpers"
    compile_target AstraGrant 5 "$grant" mac/App/{R2Account,R2Grant}.swift mac/Agent/Grant.swift
    codesign --force --sign - --options runtime --timestamp=none --identifier "$bundle.grant" "$grant"
    codesign --verify --strict --all-architectures "$grant"
fi
if [[ "$finder" == yes ]]; then
    bash mac/Drive/package.sh "$resources/Drive"
    helper="$app/Contents/Helpers/astra-finder"
    mkdir -p "$app/Contents/Helpers"
    compile_target AstraFinder 6 "$helper" "${helper_sources[@]}" mac/Finder/Finder.swift
    codesign --force --sign - --options runtime --timestamp=none --identifier "$bundle.finder" "$helper"
    codesign --verify --strict --all-architectures "$helper"
fi
codesign --force --sign - --options runtime --timestamp=none "$app"
codesign --verify --deep --strict --all-architectures "$app"

if [[ "$mode" != app-only ]]; then
    stem="Astra-FS-$version-$arch"
    ln -s /Applications "$work/volume/Applications"
    hdiutil create -quiet -volname 'Astra FS' -srcfolder "$work/volume" \
        -fs HFS+ -format UDZO "$work/$stem.dmg"
    hdiutil verify -quiet "$work/$stem.dmg"
    files=("$stem.dmg")
    if [[ "$mode" == zip ]]; then
        ditto -c -k --keepParent "$app" "$work/$stem.zip"
        unzip -tq "$work/$stem.zip"
        files+=("$stem.zip")
    fi
    for file in "${files[@]}"; do
        (cd "$work" && shasum -a 256 "$file" > "$file.sha256")
        for part in "$file" "$file.sha256"; do
            [[ ! -d "$output/$part" && ! -L "$output/$part" ]] ||
                fail "Unsafe output path $output/$part"
        done
    done
    for file in "${files[@]}"; do
        mv -f "$work/$file" "$work/$file.sha256" "$output/"
        echo "$output/$file"
    done
fi
if [[ -e "$dest" ]]; then mv "$dest" "$work/previous.app"; fi
mv "$app" "$dest"
echo "$dest"
