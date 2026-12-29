# Work with agent files on your Mac

An agent publishes its movie once. Astra FS can jump to a frame by requesting the container index and nearby samples. The Mac keeps a small range cache in memory. A separate **Download** action saves the complete original. See the [cloud trial and exact byte counts](CLOUD-VIDEO.md).

## Install and try it

For the native build use Apple Silicon and macOS 15 or newer. Build a local disk image from trusted sources or use the one you built on this Mac. The build below includes Blood, the R2 client, the Finder helper and a personal workspace with a 24-second sample. Building the sample requires Python 3.10+ and FFmpeg with libx264. FFprobe is optional.

```sh
git clone --branch main --single-branch https://github.com/mwufi/astra-fs.git
cd astra-fs
out="$HOME/Library/Caches/dev.astrafs.desktop/Build"
mac/build.sh --output "$out" --with-blood --with-finder --with-r2
(cd "$out" && shasum -a 256 -c Astra-FS-0.7.3-arm64.dmg.sha256)
open "$out/Astra-FS-0.7.3-arm64.dmg"
```

1. Drag **Astra FS** to Applications, then eject the disk image. For a single user, copy it to `~/Applications`. The local build is ad hoc signed. Follow [distribution requirements](MAC-BUILD.md) before delivering downloads to other Macs.
2. Launch **Astra FS** and choose **Open local workspace**. New personal workspaces include a sample. Select **Videos → Tide.mp4**, type `0:18`, and press **Go**. The [meter](PLAYBACK.md) shows unique file data read for this quality. The second line includes repeats across the whole viewing session, with local transfers labeled separately. Click the information button for exact counts. The totals exclude headers, TLS and server storage reads.
3. For a local agent test, choose **Workspace details → Copy agent setup**. Run the commands in a trusted shell on this Mac while the app is connected. They supply the local endpoint and exact commit. A live branch uses the worker token file and sets the branch name. A pinned version uses the read-only viewer token file. For another computer use the remote instructions below.

[On My Mac](../mac/Local/README.md) stores versions under `~/Library/Application Support/Astra FS/Local` on this Mac. The optional helper needs Python 3.10+ with SQLite from Homebrew or python.org. Remote access needs only the app and a reachable gateway. A Mac with no local Python can browse a remote workspace, preview and transfer files.

## Sign in to Astra

If the build includes an [invite-only sign-in service](../service/README.md), choose **Sign in with a passkey**. Compare the displayed code on the Mac and in the browser before approving. If a drive is already open, use **Workspace details → Sign in to Astra…**. The drive stays open. Your account session and your workspace permissions are independent. You can still open a saved R2 workspace on this Mac.

## Connect to remote storage

Choose **Cloudflare R2** for a [direct connection to a private bucket](PRIVATE-R2.md). Open a saved workspace, then choose **Finder Drive… → Open in Finder**. Use **Copy Folder to Workspace…** to review a quiet local directory and verify its published contents. Open **Workspace details** to inspect R2 traffic or give a trusted agent short-lived access.

### Connect to an independently operated gateway

Use one [private gateway](GATEWAY.md) per read audience. A trusted operator runs it on Linux with the Blood executable and a dedicated durable directory or private S3-compatible prefix. The storage provider sets capacity, availability and charges. The [operations guide](GATEWAY-OPS.md) covers the TLS proxy, service identities and upload disk. Budget for old commits and backups as well as the visible version. Data and agent access disappear when a disposable lab machine is stopped.

Use separate [credentials](GATEWAY-AUTH.md) for the viewer and each worker. A writer is restricted by branch and optionally directory. **Every token can read the whole workspace and history.** The bucket keys stay on the server. Never share your Mac token with a worker.

- Enter the HTTPS gateway origin, choose a private viewer token file, set the branch and connect. Plain HTTP is restricted to loopback for private tunnels. An agent and a viewer can use different tunnel ports. A loopback address only identifies the machine where that tunnel is open.
- **Copy agent setup** clears the shell’s previous token path and branch, sets the origin and exact commit ID, and sets the branch only for a live view. Paste it in the worker shell before setting `ASTRA_TOKEN_FILE` from its secret manager. Check the origin on that machine, then run `python3 scripts/astra.py ls --ref "$ASTRA_PIN"`. The remote setup makes no requests on its own.
- **Remember in Keychain** is optional for HTTPS. It uses the [macOS Keychain](https://developer.apple.com/documentation/security/adding-a-password-to-the-keychain). Pick a saved address from **Saved workspaces**. Supply a new token to replace the saved one on a successful connection, or use **Forget** to remove the selected credential. Revoke the grant on the server to invalidate it across devices.
- The live drive follows new publications automatically. Without a drive, choose **Refresh Branch** (⌘R) after publication. Browse older versions in **Version History**. A pinned version stays read-only. Use **Return to latest** to rejoin the current branch.

## Open a specific moment

Give the worker [the Python client](CLOUD-CLI.md) and [the video publisher](VIDEO-PUBLISH.md). Keep both scripts together. In the worker’s shell, supply `ASTRA_URL`, `ASTRA_TOKEN_FILE` and `ASTRA_BRANCH` for an existing branch with permission to write under `Movies`.

```sh
set -eu
base=$(python3 scripts/astra.py head)
# Render to a closed, self-contained local movie before the next command.
tip=$(python3 scripts/astra_video.py render.mp4 Movies/shot.mp4 \
    --base "$base" -m "Render shot")
python3 scripts/astra.py link Movies/shot.mp4 --ref "$tip" --at 72.96
```

The last command makes a link for 1:12.96. Choose a time within the movie. It sends no media to the worker. The link contains the original path, exact immutable commit and timestamp. It includes no server address or credential. Share it only with people who may see that metadata.

1. Click the `astrafs://` link or paste it via **Open Agent Link** (⌘L). If disconnected, first connect to the workspace. Review the name and time, then choose **Open Version**. The app resolves the commit solely through your current gateway.
2. **Preview** opens the matching lower-bitrate H.264 copy when present. Switch to **Original** to inspect the source at the same time. **Download** on the original’s page always saves the source. A worker can also publish the original alone with `astra.py push`. That file streams directly if the Mac supports its codec.
3. Enter seconds, `m:ss.s` or `h:mm:ss.s` and choose **Go**. Use **Copy link to this time** to get another pinned link. A later overwrite on the branch cannot retarget it.

## Keep a folder available offline

Open a writable project in **All files** and choose **Work locally…**. Review the estimated size and the per-file download limit. **Sync and open in Finder** opens an ordinary local folder. Mac applications read and save there directly. The default defers incoming files over 32 MiB. Open the on-demand drive for larger originals, or raise the limit to keep them on this Mac.

To pin your local copy, click **…** beside **Local folder** and choose **Pin Astra Offline…**. In Finder, press **Control–Command–T** with **Astra Offline** selected. If a file is missing, click **…** again to check for deferred downloads. Choose **View workspace folder** to see the branch contents.

Closing the window leaves background sync running in the menu bar. **Deleting a synced file propagates to other machines.** Pause sync before tidying up local copies. Quitting the app keeps the folder on disk. Enable **Resume sync when I reopen this workspace** to pick up edits on reconnect. [Learn about pinning the folder, reviewing deletions and resolving conflicts](FINDER.md#keep-an-offline-working-copy).

## Open the drive

Choose **Finder drive… → Open in Finder**. The [Astra FS volume](FINDER.md) shows the original filenames and file types. On a writable branch, saves, renames and deletions reach the gateway automatically. Other clients see the committed changes as they refresh. Open **Version History** to browse an immutable version. Close files before switching branches.

Choose **Finder drive… → Pin Astra FS…** and press **Control–Command–T** in Finder with **Astra FS** selected. Open **Favorites → Astra FS**, then double-click the disk inside. Finder may call the disk **Astra FS** or **Files**. Save inside that disk while connected. Items beside it stay local and can block reconnection. **Open in Finder** takes you straight to the disk.

Enable automatic mounting to reconnect when you open your local workspace or saved R2 profile. After a restart, launch Astra FS and open that same workspace. Wait for **Synced** before editing through the Favorite. To troubleshoot a stuck connection, choose **Open without mounting the drive** and follow the [recovery instructions](FINDER.md#scope-and-recovery).

The drive requires Python 3.10+ with SQLite and the full app. Every app decides how much of an open file to read. See the [AVPlayer and Quick Look measurements](PLAYBACK.md#regular-files-in-macos). For measured playback and choosing a lower-bitrate copy, use the player in Astra FS.

The mounted drive stages pending edits on this Mac. Watch for **Synced** before disconnecting. If a save conflicts with a newer edit, check for a conflict copy next to the original. Deletions affect other users on the branch. Keep an independent backup. The [gateway](GATEWAY.md) defaults to a 32 GiB per-file upload limit. Its staging budget and the v1 metadata limits apply independently.

## Playback and transfer limits

Seeking works best with indexed MP4, M4V and MOV files and short keyframe intervals. A slow link can stall a high-bitrate original. Long keyframe gaps, small files or playing through a movie can transfer most or all of it. Text previews display up to 64 KiB. For other large binary files, the byte inspector reads 256 bytes at a chosen offset. Use a new filename for a download. An occupied name or symlink stops the export before the first range request. See [the engineering notes](research/MAC-STREAMING.md) for other clients and their limits.
