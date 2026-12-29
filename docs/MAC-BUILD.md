# Build and install Astra FS on a Mac

Astra FS 0.6.0 targets macOS 14 and later. The full build includes the desktop app, a private local workspace with a sample movie and a live Finder drive. Cloud storage requires a [separate gateway](GATEWAY.md) and a workspace credential.

To test the standalone `drift` engine on Apple Silicon, see the [native Blood build and filesystem checks](BLOOD-MAC.md). The desktop installer does not include this CLI.

## Build a local installer

Use a trusted checkout on a Mac with Xcode selected, the macOS SDK and a Swift 6 toolchain. The GUI uses Swift 5 language mode. The Finder helper uses Swift 6.

- **At build time**, `--with-workspace` needs `python3` 3.10+ and `ffmpeg` with the `libx264` encoder on your shell’s `PATH`. The [sample generator](../scripts/media_lab/sample.py) renders a silent H.264 movie locally. FFprobe is optional for inspecting it.
- **To open the local workspace**, install Python 3.10+ with SQLite support. The app checks `/opt/homebrew/bin/python3`, `/usr/local/bin/python3` and `/Library/Frameworks/Python.framework/Versions/Current/bin/python3` in that order. A shell alias or virtual environment alone won’t work. The bundle contains the workspace scripts and finished movie. Playback needs no FFmpeg.
- **For remote workspaces**, the Mac can browse, preview and transfer files without Python. The optional Finder drive and local workspace need Python 3.10+ with SQLite.

From the repository root, build a universal disk image and check it before opening it.

```sh
(
  set -eu
  out="$HOME/Library/Caches/dev.astrafs.desktop/Build"
  mac/build.sh --output "$out" --universal --with-workspace --with-finder
  (cd "$out" && shasum -a 256 -c Astra-FS-0.6.0-universal.dmg.sha256)
  hdiutil verify "$out/Astra-FS-0.6.0-universal.dmg"
  open "$out/Astra-FS-0.6.0-universal.dmg"
)
```

Drag **Astra FS** onto **Applications** in the mounted image or copy it to `~/Applications` for one user. Eject the disk image, then open the installed app.

1. Choose **Open local workspace**. On first setup, open **Videos → Tide.mp4**, enter `0:18` and choose **Go**. The player may buffer this small movie in full. Reinstalling preserves existing workspaces and won’t add the sample to them.
2. Choose **Finder drive… → Open in Finder**. Confirm ordinary file names, edits and remote updates on a writable test branch. See [Finder behavior and limits](FINDER.md).
3. Follow the [Mac walkthrough](MAC.md) to connect an agent or browse a remote workspace. The [local workspace](../mac/Local/README.md) uses disk space under `~/Library/Application Support/Astra FS/Local`, including retained versions. Its loopback gateway runs only while connected.

## Build options

| Build option | Result |
| --- | --- |
| No options | Remote client, disk image and checksum for the build host’s architecture under `test-results/mac`. Both optional helpers are omitted. |
| `--output DIR` | Put the build in a dedicated directory. Relative paths start at your current directory. Rebuilding replaces previous artifacts with the same names. |
| `--app-only` | Create `Astra FS.app` and skip the archives. Existing archives stay unchanged. |
| `--universal` | Compile arm64 and x86_64 and combine each executable's slices. |
| `--zip` | Add a ZIP containing the app and a separate ZIP checksum. Incompatible with `--app-only`. |
| `--with-finder` | Sign the sidebar helper and include the private mount runtime in `Contents/Resources/Drive`. |
| `--with-workspace` | Include the [workspace scripts](../mac/Local/package.sh) and generate `Tide.mp4` before signing. |

Use a separate output directory for each feature combination. Archive names include the version and architecture only. The build renders [the icon](../mac/Packaging/Icon.swift) locally, embeds the license and signs the Finder helper, if present, before signing the enclosing app. Signatures are ad hoc with the hardened runtime enabled. The disk image is read-only and unsigned. Its SHA-256 file checks for accidental changes and cannot authenticate the publisher.

**For local use.** Apple has not notarized these builds. Gatekeeper may prevent opening an ad hoc build downloaded from another machine. Build from trusted source locally or use a signed and notarized release. Keep Gatekeeper enabled.

## Verify the bundle

Check the full build below. To inspect the installed copy, change `app` to its path in Applications.

```sh
(
  set -eu
  app="$HOME/Library/Caches/dev.astrafs.desktop/Build/Astra FS.app"
  helper="$app/Contents/Helpers/astra-finder"
  workspace="$app/Contents/Resources/Workspace"
  codesign --verify --deep --strict --all-architectures "$app"
  codesign --verify --strict --all-architectures "$helper"
  codesign -dvvv "$app"
  for binary in "$app/Contents/MacOS/AstraFS" "$helper"; do
    xcrun lipo -archs "$binary"
    xcrun lipo -verify_arch arm64 "$binary"
    xcrun lipo -verify_arch x86_64 "$binary"
  done
  test -s "$workspace/local.py"
  test -s "$workspace/scripts/astra.py"
  test -s "$workspace/Tide.mp4"
)
```

Expect `Identifier=dev.astrafs.desktop`, `Signature=adhoc` and both architectures for each executable. Run the application on each hardware and macOS version you intend to support.

If FFprobe is installed, check for a 24-second, 1280 × 720 H.264 video.

```sh
app="$HOME/Library/Caches/dev.astrafs.desktop/Build/Astra FS.app"
ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,width,height:format=duration \
  -of default=noprint_wrappers=1 "$app/Contents/Resources/Workspace/Tide.mp4"
```

The build signs the app inside a temporary directory. A sync service can add Finder metadata to a loose app after it reaches a synced checkout, causing strict verification to fail. We saw this on a File Provider managed Documents folder. Build again with the non-synced output directory above or verify the copy inside the disk image. See [Apple's explanation of Finder metadata and code signing](https://developer.apple.com/library/archive/qa/qa1940/_index.html).

The [app property list](../mac/Packaging/Info.plist) declares [local networking](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsallowslocalnetworking) and includes [IP address exceptions](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsexceptiondomains) for `127.0.0.1` and `::1`. The app must also validate the endpoint before sending a bearer token. Use HTTPS for remote gateways. Reserve HTTP for a private local endpoint such as a loopback SSH tunnel.

## Run local integration checks

From the repository root on macOS, run the checks with the full build prerequisites. They use temporary data and loopback services. The packaging and Finder tests briefly mount local volumes.

```sh
mac/Packaging/test.sh
python3 -IB mac/Local/test_local.py -v
python3 -IB mac/Tests/test_workspace_api.py -v
python3 -IB mac/Playback/Tests/test_playback.py -v
python3 -IB mac/Tests/test_finder_desktop.py -v
```

The packaging check uses a temporary app, helper and simulated workspace. It verifies checksums, signatures and the Applications link, launches the fixture from both the mounted image and unpacked ZIP, then checks that a failed compilation preserves the last working build. The other checks exercise the packaged local gateway, Swift transfers, AVFoundation seeking and Finder links. Check the output for skipped tests. For large remote movies, see [the cloud playback trial](CLOUD-VIDEO.md).

## Before distributing to other Macs

An authorized release owner should follow Apple's [distribution signing](https://developer.apple.com/documentation/xcode/creating-distribution-signed-code-for-the-mac), [disk image packaging](https://developer.apple.com/documentation/xcode/packaging-mac-software-for-distribution) and [notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) procedures. The local script neither uses a personal identity nor submits anything to Apple.

1. Confirm the bundle identifiers, build number, release version and entitlements. Build and test a fresh universal bundle in a local directory. Confirm the exact sources and packaged helper match the release.
2. Stage the app in a fresh directory with an Applications symlink. Use the release team's **Developer ID Application** certificate and a secure timestamp. Sign the helper first if present, then sign the enclosing app. Preserve the hardened runtime. Verify all architectures with `codesign --verify --deep --strict --all-architectures`.
3. Create a new read-only image from the signed staging directory with `hdiutil create -srcfolder`. Sign the disk image with Developer ID Application, a distinct disk image identifier and a secure timestamp.
4. After approval to send the build to Apple, submit the signed image with `xcrun notarytool submit` using a Keychain profile and `--wait`. Check for **Accepted** and review the service log. If rejected, address the reported issue and rebuild.
5. Run `xcrun stapler staple` and `xcrun stapler validate` on the approved image. Recompute the SHA-256 digest after stapling. Verify a fresh browser download with Gatekeeper on another Mac, including an offline install. Test the viewer and optional helper again before publishing.
