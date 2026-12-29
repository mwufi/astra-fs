#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
out="${1:-test-results/mac-checks}"
mkdir -p "$out"
flags=(-swift-version 5 -target "$(uname -m)-apple-macosx14.0" -parse-as-library -warnings-as-errors)
xcrun swiftc "${flags[@]}" mac/Playback/Sources/*.swift mac/Playback/Proof/PlaybackProof.swift -o "$out/decode"
xcrun swiftc "${flags[@]}" mac/Playback/Sources/*.swift mac/App/{Helpers,R2Account,FolderClient,Offline,Workspace,WorkspaceAPI,FileLink,Preview}.swift \
    mac/Tests/SeekProof.swift -o "$out/seek"
