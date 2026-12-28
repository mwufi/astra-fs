# Historical Finder bridge from 0.5.1

**Compatibility tests only.** The [0.6 drive](FINDER.md) replaced this desktop integration. The app no longer opens the virtual file links below. The standalone Swift helper remains available for reproducing the original WebDAV experiments.

[astra-finder](../mac/Finder/Finder.swift) mounts a single [Astra gateway](GATEWAY.md) snapshot using the WebDAV client built into macOS. **Use `--safe-previews` for browsing.** It replaces movies and files larger than 8 MiB with small documents that open in Astra FS. Finder can still download other visible files in full, including files next to the selected one.

The helper is optional and runs independently of the desktop app. It needs no kernel extension, privileged installer, Apple signing identity or persistent mount registration.

## Keep Astra FS in the Finder sidebar

1. In the desktop app choose **Finder drive…** and **Pin in Finder…**. When Finder selects the **Astra FS** folder, press [Control–Command–T](https://support.apple.com/en-us/102650) or [drag the folder into Favorites](https://support.apple.com/guide/mac-help/mchl83c9e8b8/mac).
2. Choose **Open in Finder** to mount the current snapshot. Open your Favorite to find the connected drive. For a personal local workspace you can also enable **Mount automatically when I open this local workspace**.
3. To see mounted servers under **Locations**, check **Finder → Settings → Sidebar → Connected servers** and expand Locations. [Finder settings](https://support.apple.com/guide/mac-help/mchlp1039/mac) control which categories are visible. The helper leaves them unchanged.

After you eject or quit, open **Astra FS** under Favorites and double-click **Connect to Astra FS**. This local document opens the installed app. If you enabled automatic mounting for your personal local workspace, Astra FS can reopen it. Otherwise choose the workspace in the app. If a drive is already connected, the shortcut reveals it in Finder.

The Favorite points to a private folder on your Mac. Pin the folder selected by Astra FS. A shortcut directly to the mounted snapshot or its temporary server address can become stale after ejection. Pinning does not cache a workspace or keep the helper running.

## Run from the checkout

Build on a Mac with a Swift 6 toolchain. The script targets macOS 13 or newer on the build machine's architecture. Pass the trusted gateway origin and an optional branch or commit ID. The default branch is `main`. This example uses the viewer file from the [local gateway setup](GATEWAY.md#try-the-service-on-a-linux-host). Set `work` to that private directory only if the credential is on this Mac. An existing secret manager can also pipe the token directly.

```sh
mac/Finder/build.sh
test-results/finder/astra-finder http://127.0.0.1:8787 main --safe-previews < "$work/access/viewer.token"
```

The process stays in the foreground. On success it prints one JSON line with `path` and `commit`. In Finder, press **Shift–Command–G** and paste the path. Safe mode requests a browsable volume named **Astra FS**. Close files and press **Control–C** in the terminal to eject. Ejecting the volume in Finder also ends the helper. Start it again to see a newer commit.

To prepare the Favorites folder without credentials, network access or a mount, run `test-results/finder/astra-finder --prepare-sidebar`. It returns one JSON line with the stable `path` and exits. The destination is `~/.astra-fs/Sidebar/Astra FS`. Reserve this folder for the helper. It refuses to present unexpected files, symlinks, foreign mounts and unsafe permissions. Your personal workspace data stays in its own location.

**If an earlier Favorite opens an empty folder**, choose **Pin in Finder…** in the updated app and add the new folder. You can remove the old sidebar shortcut in Finder. Keep any existing local files in place.

Preparing the folder or opening a safe drive creates `Connect to Astra FS.astradrive` if missing. The helper stages the file privately and publishes it with exclusive rename. It never replaces an existing item. The exact UTF-8 contents are `{"action":"connect","v":1}` without a trailing newline. The document carries no gateway, token, workspace name, path or branch. Both the helper and app require the expected location, a single regular file owned by the current user, mode 0600 and matching bytes. The app ignores copies outside this folder. The shortcut remains after ejection. Direct mode leaves it alone.

Use a read-only credential. The helper reads one raw token line from noninteractive stdin. Keep the token out of command arguments, URLs, logs and environment variables. Use HTTPS for a remote origin. Plain HTTP is accepted only on `127.0.0.1`, `[::1]` or `localhost`. The origin cannot include credentials, a path prefix, a query or a fragment.

## Safe previews and direct mode

The argument order is `ORIGIN REF --safe-previews`. Specify `main` or a commit ID explicitly with the flag. For each regular file whose name ends in `.mp4`, `.m4v` or `.mov` in any case, and each regular file over 8,388,608 bytes, the helper appends `.astrafile` to the original name. A non-movie of exactly 8 MiB stays directly readable. The folder hierarchy is unchanged.

For example, `edits/Scene.MOV` appears only as `edits/Scene.MOV.astrafile`. Its entire UTF-8 JSON body has three fields. The commit is the pinned snapshot ID, and the path preserves the exact original relative name.

```json
{"v":1,"commit":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","path":"edits/Scene.MOV"}
```

No server address or credential is embedded. Copying the document copies only the reference. The helper serves it from memory, including HEAD, whole reads and byte ranges. The original path returns 404 on this mount. The app must use its active authenticated session to fetch the original. Keep the [native video reader](PLAYBACK.md) in the playback path.

Safe mode refuses to mount if appending the suffix exceeds 255 UTF-8 bytes in a component or 4,096 bytes in the path, or if the result conflicts with an existing or generated name, including case and Unicode normalization collisions. A raw file that would remain directly readable with the reserved `.astrafile` extension also blocks the mount to prevent impersonating a generated document. The helper never silently falls back to direct mode.

Omitting the flag selects **direct mode**. The command accepts `ORIGIN [REF]`, warns on stderr and exposes the original regular files. It requests a hidden mount to reduce automatic previews. Use it only when full transfers and local OS caching are acceptable.

## App integration

1. Launch the executable as a child with Foundation `Process`. Give it a private stdin `Pipe` and a separate stdout pipe. Pass `[origin.url.absoluteString, commit, "--safe-previews"]`. Write the token followed by one newline to stdin and close the writing end.
2. Parse the first stdout line as JSON. Verify the returned pin and keep the process alive. Use the returned path as the volume root. To reveal a file, append only validated components from that snapshot, include the generated suffix where applicable, and call [NSWorkspace.activateFileViewerSelecting](https://developer.apple.com/documentation/appkit/nsworkspace/activatefileviewerselecting%28_%3A%29). The [Finder test](../mac/Finder/Tests/Reveal.swift) shows the call. Validate incoming documents against the active volume, pin and tree. Treat the path as untrusted and never use it as a URL.
3. On disconnect, close any open files, call `terminate()` and wait for exit. The helper handles SIGTERM, SIGINT, SIGHUP and SIGQUIT, checks for parent exit and watches the mount table for ejection. It checks both mount path and source before requesting [unmount without UI](https://developer.apple.com/documentation/foundation/filemanager/unmountvolume%28at%3Aoptions%3Acompletionhandler%3A%29). A failed eject or a crash can leave a disconnected volume. Close applications using it and eject that specific volume in Finder. No force-unmount or recursive deletion is performed.

The [sidebar helper](../mac/Finder/Sources/Sidebar.swift) reserves a fresh `Drive-<UUID>` directory per snapshot. Its system [volume name](https://developer.apple.com/documentation/foundation/urlresourcevalues/volumelocalizedname) is **Astra FS**. This keeps delayed document-open requests from resolving against a new snapshot at the same path. The helper removes only its own empty mountpoint and preserves the Favorites folder. After a crash, preparing the sidebar can reclaim an unmounted, empty directory with a matching ownership marker and no live lock.

The [desktop build](../mac/build.sh) accepts `--with-finder` to bundle the helper at `Contents/Helpers/astra-finder`. Test packaging, document association, sandbox access, network-volume privacy prompts and the target macOS versions before distributing it. The command-line test and Finder may have different access to a network volume.

## Access and data flow

- The helper issues one `GET /v1/tree?ref=…` and validates the returned 64-digit lowercase hexadecimal commit. All file requests carry that exact ID and the original tree path. A branch advance has no effect on the mounted snapshot. There is no background refresh.
- NetFS receives a fresh 256-bit random local password for each mount through its separate password parameter. Only the helper receives the gateway bearer token. The WebDAV server binds an ephemeral port on IPv4 `127.0.0.1`, checks the exact Host header, rejects browser Origin headers and requires HTTP Basic authentication even for metadata. The app's local sidebar directories require owner-only mode 0700, no extended ACLs and no symlinks. An app with permission to read the mounted volume can read its visible files and documents. Safe previews limit automatic transfers. Gateway authorization still controls the underlying snapshot.
- The [WebDAV adapter](../mac/Finder/Sources/WebDAV.swift) supports OPTIONS, PROPFIND at depth 0 or 1, HEAD and GET. PROPFIND returns a fixed property set. It ignores the request XML. The mount requests read-only, no-execute, no-device, no-setuid and quarantine flags. The server rejects mutations independently. File modes and links are not reproduced. Link targets are never followed.
- Paths are resolved strictly against the tree. Components are decoded once. Empty components, dot segments, decoded separators, backslashes, ASCII controls and names over 255 UTF-8 bytes are rejected. Invalid trees fail closed, including duplicate or canonically equivalent names, missing parents and paths over 4,096 bytes. macOS can impose shorter usable paths. The root may be implicit.
- The [reader](../mac/Finder/Sources/Snapshot.swift) accepts a single byte range and splits large responses into sequential gateway requests. The first window is at most 256 KiB. It doubles to a maximum of 4 MiB as the client accepts data. Each reply must have status 206, matching Content-Range and exactly the expected number of bytes. When supplied, the reader checks X-Astra-Commit and X-Astra-SHA256 and pins a strong ETag for subsequent If-Match requests. It refuses redirects. Failure before the first block yields 502. A later failure terminates the incomplete stream.
- The helper uses an ephemeral URL session without cookies, saved credentials or a response cache. It has eight socket workers, a 32 MiB tree response limit and a 64 MiB directory XML limit. The complete index lives in memory. The OS can cache local copies, and overlapping reads or cancelled previews can transfer extra data. A credential revocation can stop new gateway reads but cannot recall cached bytes.

## Verification on this Mac

Run these checks from the checkout root. The fixture uses generated credentials, a private test folder and a temporary test build. It binds only loopback. The optional reference gateway uses a temporary store. The Finder probe briefly opens a real Finder window and selects a synthetic file. The separate POSIX probe can require permission for the invoking app to access network volumes.

```sh
python3 -B mac/Finder/Tests/test_finder.py
env -u DRIFT_BIN python3 -B mac/Finder/Tests/test_finder.py --gateway --mount
env -u DRIFT_BIN python3 -B mac/Finder/Tests/test_finder.py --gateway --mount --safe-previews
env -u DRIFT_BIN python3 -B mac/Finder/Tests/test_finder.py --gateway --finder --safe-previews
env -u DRIFT_BIN python3 -B mac/Finder/Tests/test_finder.py --gateway --finder
python3 -B mac/Finder/Tests/test_finder.py --mount-read
```

On Apple silicon with macOS 27.3.1 and Swift 6.4.4, the suite with the reference gateway and a temporary mount runs 15 tests. It covers authorization, traversal, link omission, encoded filenames, malformed trees and upstream replies, range boundaries, digest and ETag failures, private folder permissions, concurrent shortcut creation, malformed shortcuts, slot replacement, crash recovery, read-only mount flags and ejection. Safe preview tests check the exact document fields, whole and partial reads, inaccessible original paths, all three movie extensions, the 8 MiB threshold, 255-byte names, overflow and collisions. App document opening and remote TLS were outside these checks.

| Experiment | Observed gateway file payload |
| --- | ---: |
| Mount before opening Finder | 0 bytes |
| Safe preview document for a 9,437,215-byte reference gateway file, whole and range reads | 0 bytes |
| Finder revealing a safe preview for a 16,777,235-byte text file alongside a 524,288-byte `.MoV` | 0 file requests for either original |
| Metadata for a 9,437,215-byte reference gateway file after advancing main | 0 bytes |
| Direct DAV request for the last 4,096 bytes of that pinned file | 4,096 bytes in one range |
| Subsequent full DAV read of the original version | 9,437,215 bytes in six ranges |
| Finder selecting a 16,777,235-byte text file in direct mode | 3,670,016 bytes across six overlapping requests covering the first 2,097,152 bytes |
| Unselected 524,288-byte text file in the same folder | 720,896 bytes across three requests covering the entire file |

The last two rows describe one six-second observation after Reveal. They count buffers requested from the fixture, including overlap. Finder preview preferences, cache state, file type and timing can change them. The direct sparse request proves the bridge honors Range. The separate `--mount-read` probe timed out after 30 seconds in `open` before the 4 KiB POSIX `pread` could run. That probe is unresolved. No privacy settings were changed. The temporary volume was ejected after the timeout.

## Why WebDAV for this helper

Apple's [mount_webdav manual](https://github.com/apple-oss-distributions/webdavfs/blob/main/mount.tproj/mount_webdav.8) describes the built-in client and its read-only behavior. Apple's published [file-open implementation](https://github.com/apple-oss-distributions/webdavfs/blob/main/mount.tproj/webdav_file.c) and [network code](https://github.com/apple-oss-distributions/webdavfs/blob/main/mount.tproj/webdav_network.c) show a local cache and downloads on open. The running OS can behave differently from the published source. The measurements above are the practical limit of the claim.

A [replicated File Provider](https://developer.apple.com/documentation/fileprovider/replicated-file-provider-extension) would give Finder a managed location and OS-managed local copies. [Incremental fetching](https://developer.apple.com/documentation/fileprovider/nsfileproviderincrementalcontentfetching) reuses an existing version when applying changes. [Partial fetching](https://developer.apple.com/documentation/fileprovider/nsfileproviderpartialcontentfetching) can service a minimum aligned range for partial POSIX reads. Apple documents that file coordination and whole-file cloning can request the entire file. Shipping this option needs a provisioned host and extension, an enumerator, domain management and a full-content fallback.

[FSKit](https://developer.apple.com/documentation/fskit/) is the stronger candidate for controlling filesystem-level random access. Its [volume read handler](https://developer.apple.com/documentation/fskit/fsvolume/readwritehandler) receives offsets and lengths. Kernel read-ahead and application behavior still need measurement. Apple's [passthrough sample](https://developer.apple.com/documentation/fskit/building-a-passthrough-file-system) requires an app extension and user enablement in System Settings. Neither extension was installed or registered for this work.

## Check the desktop handoff without opening Finder

Run the [desktop integration test](../mac/Tests/test_finder_desktop.py) on macOS 14 or later with a Swift 6 toolchain, Python 3.10+ and FFmpeg with libx264. The mount test skips if FFmpeg is missing. The document declaration check runs independently.

```sh
python3 -IB mac/Tests/test_finder_desktop.py -v
python3 -IB mac/Tests/test_finder_desktop.py --external-eject -v
python3 -IB mac/Tests/test_finder_desktop.py --home-mount -v
```

The optional `--home-mount` case optimizes both executables and signs the helper with an ad hoc hardened-runtime signature. It mounts in a fresh private test home under `~/.astra-mount-<random>/` and removes its own test files after ejection. The test helper refuses the real user home. No personal workspace or Finder Favorite is used.

**Diagnosing NetFS error 1.** On macOS 27.3.1 the system rejected an otherwise valid synthetic mount under `~/Library/Application Support/` during the NetFS call. This happened with debug, optimized and hardened builds. The same signed helper succeeded beneath a hidden directory directly in the home folder and in a longer temporary path. The current mount uses the hidden home folder. If a mount still fails, verify the parent location and permissions and check the NetAuthSysAgent diagnostic for the failed attempt. The helper needs no elevated privileges or privacy-setting changes.

The test starts an isolated reference gateway and publishes a generated H.264 movie, an asset over 8 MiB and several filename cases. A [headless app entry point](../mac/Tests/FinderDesktopChecks.swift) exercises `Companion.prepareSidebar` and `Companion.mount` with a private test home. It verifies a read-only WebDAV mount on a pinned commit after the branch moves, rejects a colliding link name and tests the 255-byte filename boundary. It checks both document type declarations, validates the original reconnect shortcut, rejects copied or forged locations, resolves four links against the active volume, requests two exact ranges and confirms a browsable volume named **Astra FS**. Both app-initiated ejection and an external macOS unmount preserve the same Favorites folder and shortcut while removing the session mountpoint.

The probe inspects the production `Snapshot` listing and generated document bytes in-process at the same pin. It avoids a separate POSIX open on the network volume. The local gateway recorded zero file payload bytes through mount and link resolution, then 4,096 bytes from the end of the 8,388,645-byte asset and 1,024 bytes from the end of the movie. These counts exclude metadata. Launch Services dispatch, Finder double-clicks, Quick Look and video decoding are outside this test.
