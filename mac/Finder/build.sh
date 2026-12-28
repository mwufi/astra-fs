#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
out=test-results/finder
mkdir -p "$out"
xcrun swiftc -swift-version 6 -O -warnings-as-errors -module-cache-path "$out/modules" \
    -target "$(uname -m)-apple-macosx13.0" -parse-as-library mac/Finder/Sources/*.swift \
    mac/Finder/Finder.swift -o "$out/astra-finder"
