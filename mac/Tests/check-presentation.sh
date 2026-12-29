#!/bin/bash
# macOS only. Pass a new output directory to keep the synthetic PNGs.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
work="$(mktemp -d "${TMPDIR:-/tmp}/astra-presentation.XXXXXXXX")"
trap 'rm -rf "$work"' EXIT
contents="$work/Presentation Test.app/Contents"
out="${1:-$work/screens}"
mkdir "$out"
mkdir -p "$work/home" "$work/tmp" "$contents/MacOS" "$contents/Helpers" "$contents/Resources/Workspace"
cat > "$contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>dev.astrafs.synthetic.presentation</string>
<key>CFBundleExecutable</key><string>Presentation</string>
<key>CFBundleIconFile</key><string>Astra.icns</string>
<key>LSBackgroundOnly</key><true/>
</dict></plist>
EOF
# Only resource availability matters. None of the helpers can run.
touch "$contents/Resources/Workspace/"{local,r2}.py "$contents/Helpers/astra-finder"
chmod 700 "$contents/Helpers/astra-finder"

# Give the test extensions file-private access only inside this throwaway build.
cat mac/App/{Workspace,FolderTransferForm}.swift mac/Tests/DesktopPresentationChecks.swift > "$work/Fixture.swift"
sed '/^@main$/d' mac/App/Desktop.swift > "$work/Desktop.swift"
# The connected details sheet normally polls the R2 helper. Give its meter
# deterministic in-memory totals and never send a request from this fixture.
sed -e 's/try? await api.r2Traffic()/DesktopPresentationChecks.sampleTraffic/' \
    -e 's/var counters: R2Traffic?$/var counters: R2Traffic? = DesktopPresentationChecks.sampleTraffic/' \
    mac/App/R2Views.swift > "$work/R2Views.swift"
grep -q 'counters = DesktopPresentationChecks.sampleTraffic' "$work/R2Views.swift"
sources=("$work/Fixture.swift" "$work/Desktop.swift" "$work/R2Views.swift" mac/Playback/Sources/*.swift mac/Tests/AccountSignInChecks.swift)
for source in mac/App/*.swift; do
    case "$source" in
        mac/App/Desktop.swift|mac/App/R2Views.swift|mac/App/Workspace.swift|mac/App/FolderTransferForm.swift) continue ;;
    esac
    sources+=("$source")
done
isolated=(/usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin LANG=en_US.UTF-8 HOME="$work/home"
          CFFIXED_USER_HOME="$work/home" TMPDIR="$work/tmp/" CLANG_MODULE_CACHE_PATH="$work/cache")
binary="$contents/MacOS/Presentation"
"${isolated[@]}" xcrun --sdk macosx swift -swift-version 5 mac/Packaging/Icon.swift "$work/Astra.iconset"
"${isolated[@]}" iconutil -c icns "$work/Astra.iconset" -o "$contents/Resources/Astra.icns"
"${isolated[@]}" xcrun --sdk macosx swiftc -swift-version 5 -parse-as-library -warnings-as-errors \
    -target "$(uname -m)-apple-macosx14.0" "${sources[@]}" -o "$binary"
profile="$(printf 'https://%032d.r2.cloudflarestorage.com\nstudio-samples\nastra' 0 | /usr/bin/shasum -a 256 | cut -d ' ' -f 1)"
"${isolated[@]}" ASTRA_PRESENTATION_DIR="$out" "$binary" --open-r2 "$profile" --mount
