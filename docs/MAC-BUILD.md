# Build and install Astra FS on a Mac

Astra FS 0.5.0 targets macOS 14 and later. Its gateway runs separately. Building the app creates no storage account, grants no access to a workspace and sends no code to a signing service.

## Build a local installer

Use a trusted checkout on a Mac with Xcode selected, the macOS SDK and a Swift 6 toolchain. The GUI uses Swift 5 language mode. The optional Finder helper uses Swift 6. From the repository root, run the following.

```sh
out="$HOME/Library/Caches/dev.astrafs.desktop/Build"
mac/build.sh --output "$out" --universal
cd "$out"
shasum -a 256 -c Astra-FS-0.5.0-universal.dmg.sha256
hdiutil verify Astra-FS-0.5.0-universal.dmg
open Astra-FS-0.5.0-universal.dmg
```

Drag **Astra FS** onto **Applications** in the mounted image. You can instead copy it to your own `~/Applications` directory. Eject the disk image, then open the installed app. Use your gateway address and a viewer credential. The app needs no cloud storage keys.

| Build option | Result |
| --- | --- |
| No options | App, disk image and checksum for the build host's architecture under `test-results/mac` |
| `--output DIR` | Put the build in a dedicated directory. Relative paths start at your current directory. Rebuilding replaces previous artifacts with the same names. |
| `--app-only` | Create `Astra FS.app` and skip the archives. Useful when iterating on the GUI. |
| `--universal` | Compile arm64 and x86_64 and combine each executable's slices. |
| `--zip` | Add a ZIP containing the app and a separate ZIP checksum. |
| `--with-finder` | Also build and sign the optional `Contents/Helpers/astra-finder` executable. |
| `--with-workspace` | Include a local workspace and generate `Tide.mp4` before signing. The build needs Python 3.10+, FFmpeg and FFprobe. |

Use a separate output directory for each combination of optional features. All configurations use the same artifact names. The build renders [the icon](../mac/Packaging/Icon.swift) locally, embeds the license and signs the staged helper, if present, before signing the enclosing app. Signatures are ad hoc with the hardened runtime enabled. The disk image is read-only. Its SHA-256 file checks for accidental changes and does not authenticate the publisher.

**For local use.** Apple has not notarized these builds. Gatekeeper may prevent opening an ad hoc build downloaded from another machine. Build from trusted source locally or use a signed and notarized release. Keep Gatekeeper enabled.

## Verify the bundle

```sh
app="$HOME/Library/Caches/dev.astrafs.desktop/Build/Astra FS.app"
codesign --verify --deep --strict --all-architectures "$app"
codesign -dvvv "$app"
xcrun lipo -archs "$app/Contents/MacOS/AstraFS"
```

The expected identifier is `dev.astrafs.desktop`. A local build reports `Signature=adhoc`. A universal build lists both architectures. The architecture list confirms which slices exist. Run the application on each hardware and macOS version you intend to support.

The build signs the app inside a temporary directory. A sync service can add Finder metadata to a loose app after it reaches a synced checkout, causing strict verification to fail. We saw this on a File Provider managed Documents folder. Build again with the non-synced output directory above or verify the copy inside the disk image. See [Apple's explanation of Finder metadata and code signing](https://developer.apple.com/library/archive/qa/qa1940/_index.html).

The [app property list](../mac/Packaging/Info.plist) declares [local networking](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsallowslocalnetworking) and includes [IP address exceptions](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsexceptiondomains) for `127.0.0.1` and `::1`. The app must also validate the endpoint before sending a bearer token. Use HTTPS for remote gateways. Reserve HTTP for a private local endpoint such as a loopback SSH tunnel.

Run `mac/Packaging/test.sh` from the repository root to test packaging with a temporary app, helper and simulated workspace. It checks the basic and fully bundled variants, verifies checksums and signatures, executes the native fixture from a mounted read-only image and unpacked ZIP, checks the Applications link and ensures a failed compilation leaves the previous build usable. The fixture never installs an app. Gateway access, media seeking and Finder integration require separate end-to-end tests.

## Before distributing to other Macs

An authorized release owner should follow Apple's [distribution signing](https://developer.apple.com/documentation/xcode/creating-distribution-signed-code-for-the-mac), [disk image packaging](https://developer.apple.com/documentation/xcode/packaging-mac-software-for-distribution) and [notarization](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution) procedures. The local script neither uses a personal identity nor submits anything to Apple.

1. Confirm the bundle identifiers, build number, release version and entitlements. Build and test a fresh universal bundle in a local directory. Confirm the exact sources and packaged helper match the release.
2. Stage the app in a fresh directory with an Applications symlink. Use the release team's **Developer ID Application** certificate and a secure timestamp. Sign the helper first if present, then sign the enclosing app. Preserve the hardened runtime. Verify all architectures with `codesign --verify --deep --strict --all-architectures`.
3. Create a new read-only image from the signed staging directory with `hdiutil create -srcfolder`. Sign the disk image with Developer ID Application, a distinct disk image identifier and a secure timestamp.
4. After approval to send the build to Apple, submit the signed image with `xcrun notarytool submit` using a Keychain profile and `--wait`. Check for **Accepted** and review the service log. If rejected, address the reported issue and rebuild.
5. Run `xcrun stapler staple` and `xcrun stapler validate` on the approved image. Recompute the SHA-256 digest after stapling. Verify a fresh browser download with Gatekeeper on another Mac, including an offline install. Test the viewer and optional helper again before publishing.
