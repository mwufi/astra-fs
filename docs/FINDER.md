# Astra FS in Finder

For day-to-day edits, keep a local working folder on the Mac and let Astra FS sync it in the background. To browse a larger library or read part of an original, open the Finder drive. Both can use the same private workspace.

![APFS working folder and on-demand reads](benchmarks/working-folder.svg)

## Choose which files to keep on this Mac

| What you need | Choose |
| --- | --- |
| Work at local disk speed, including offline | **Work locally…** keeps regular files in **Astra Offline**. A mount is optional. |
| See the whole branch and open an excerpt | **Finder drive…** mounts an on-demand volume. A stalled macOS eject is still a [known risk](#scope-and-recovery). |
| Inspect a particular revision at a timestamp | Use the [built-in player](MAC.md#playback-and-transfer-limits). |
| Archive dependencies once, then verify and restore them | Use [Copy Folder to Workspace](PRIVATE-R2.md). |

### Keep an offline working copy

1. In **All files**, open a project on a writable branch and choose **Work locally…**. You can also right-click a folder. Check the workspace, branch and folder carefully. Selecting the root includes eligible files across the entire branch.
2. Choose a download limit per file. The default is **32 MiB each**. Choose **256 MiB**, **1 GiB** or **No size limit** to include larger media. The size estimate covers current files. There must be space for new files and complete replacements. Future additions can consume more disk.
3. Choose whether to resume on reconnect. **Sync and open in Finder** creates or reopens a private, ordinary folder. Work in this folder for local reads, seeks and saves. One selected folder can sync at a time. The Finder drive and the in-app player have separate read paths.
4. Choose **Local folder** in the sidebar or press **⇧⌘L** to open your copy again. To add it to Favorites, click **…** beside **Local folder** and choose **Pin Astra Offline…**. In Finder, press **Control–Command–T** with **Astra Offline** selected. The Favorite opens your local files even when Astra FS is closed.
5. Close the window to leave sync running. Use the menu bar to open your folder, show Astra FS, manage sync or pause. **Pause sync** keeps the files and disables automatic restart. To resume a paused copy, select the same branch and folder and choose **Work locally…** again. **Change settings…** leaves sync running until you choose **Apply settings**.
6. **Quit**, disconnect, switching branches or visiting a historical snapshot stops that folder’s helper. Edits stay local until the next successful pass. With resume enabled, reopening the same workspace on that branch starts the helper again after a successful first sync. Astra checks the credential, grant, folder identity and saved state. If resuming would delete items, it pauses for review first. Check both copies. The dialog shows the counts and up to three example names per side. Choose **Resume sync… → Apply and resume** only if the removals are intended. A changed branch revision or a different list requires a new review.

**Edits and deletions sync in both directions.** Removing a tracked file while sync is active deletes it for peers. Pause before reorganizing files locally. Lowering the download limit leaves existing copies in place. It never frees space automatically. Keep a separate backup.

If **Local folder** shows **2 over limit**, Astra FS deferred two downloads. Files over the limit may be missing or out of date in **Astra Offline**. Click **…** beside **Local folder** to see the count under **Eligible files synced with limits**. Dot names and protected files are excluded from sync and do not appear in these status counts. Choose **View workspace folder** to check the branch before replacing a missing file. **Unsent edits** means a local version conflicts with a deferred remote file. Choose **Change settings…**, raise the download limit and choose **Apply settings** to reconcile the two copies. An unambiguous peer rename can reuse verified local bytes without downloading the original again.

A local save finishes before publication. Local changes wake the helper using macOS file events. The helper checks remote access and the branch about every three seconds. With the watcher active, an idle folder can skip up to three local scans. A missed event is normally caught within about twelve seconds. Without a watcher, every poll scans both sides. Transfers and retries can take longer. Wait for the workspace revision to advance and confirm important files from a second client before removing any source material. See [measurements and test conditions](benchmarks/working-folder.md).

The Mac tests whether the volume supports guarded removal before syncing. Open readers and writers can delay a replacement. Close the document if sync keeps retrying. Use closed-file handoffs for editors, renders and databases. For collaborative editing, keep application caches and live databases outside the shared folder. Finish a render elsewhere on the same volume and move it into the working folder when it is ready.

The [folder client](SYNC.md) syncs eligible regular files and directories. Dotfiles, protected names, files ending in `.key` and editor backups are excluded. The setup size estimate is approximate and can include protected names. The **over limit** count covers large files, not exclusions. Git control files such as `.gitignore` and `.gitattributes` stay local, while the client does not apply their ignore rules to visible build output. A selected `node_modules` tree with excluded entries stops rather than appearing fully synced. Visible symbolic or hard links also stop a sync pass. A typical package-manager dependency tree needs the separate archive workflow. Pause sync before renaming a tracked file into an excluded name because its previous shared path can be deleted.

The client binds the copy and private state to the same location, gateway, branch, credential and subdirectory under `~/.astra-fs/Offline`. Keep those files in place. A changed loopback port for the same personal workspace is supported. A different gateway, token or selected folder can create a separate copy. Avoid overlapping copies. A missing or moved remote root pauses sync. Compare both trees before reconnecting.

### Connect and pin the on-demand drive

If the sidebar shows **Synced** under **Finder drive…**, use the disk icon labeled **Open in Finder**. It opens the mounted branch directly. From the pinned folder, open the disk inside it before dragging files in.

1. [Install the full Mac build](MAC-BUILD.md) and Python 3.10 or later with SQLite. Open a [private R2 profile](PRIVATE-R2.md), a local workspace or the same gateway and branch as an agent.
2. Choose **Finder drive…**. Confirm the workspace and write access. Choose **Pin Astra FS…**. In Finder, press **Control–Command–T** with the **Astra FS** folder selected to add it to Favorites. For local and saved R2 workspaces you can enable **Mount automatically when I open this workspace**.
3. Return to the app and choose **Finder drive… → Open in Finder** to go straight to the mounted **Files** folder. From Favorites, choose **Astra FS** and open the disk inside it. Its displayed name can be **Astra FS** or **Files**. Only changes **inside Files while connected** sync. Dropping something next to Files saves it on your Mac and can prevent a later connection. While connected, right-click a file in the app and choose **Show in Finder** to select it by name. When disconnected, Files contains a reconnect action. Move any unexpected local files to safety before reconnecting.
4. Save a file and wait for **Synced**. A [folder sync agent](SYNC.md) receives changes on its next pass. The Mac polls for other clients’ updates. Close files before changing branches, viewing a different revision or ejecting. Choose **Eject Astra FS** to disconnect the drive. Your Favorite stays in place.

The [Favorite](https://support.apple.com/guide/mac-help/mchl83c9e8b8/mac) points at the local directory `~/.astra-fs/Sidebar/Astra FS`. The drive mounts on the `Files` child. Keeping the parent on the Mac’s disk preserves its bookmark across reconnects. The mount uses `nobrowse` to suppress a duplicate server entry under Locations. No administrator permission, kernel extension or system-wide NFS service is required.

If the app shows **Outside drive**, a local item is sitting beside the disk. Open the Favorite and move the item somewhere safe. To share it, copy it inside the connected disk and wait for **Synced**. This warning checks the parent’s directory entries every few seconds and reports only a status. It never moves an item or sends its name to the gateway. **Check Favorite** means the helper could not check this location.

If you pinned an earlier build while its volume was online and the Favorite stops resolving, remove the old Favorite from the sidebar and repeat step 2. Do this after the old volume finishes ejecting. Removing a sidebar item leaves the files in place.

A separate [Astra Locations prototype](FINDER-LOCATIONS.md) targets a direct entry in the Locations section. It requires a signed File Provider extension and is outside the desktop installer.

## What persists

| Activity | Behavior |
| --- | --- |
| Read | A 128 KiB page cache serves reads from pinned ranges. The foreground cache holds up to 32 MiB. A separate 8 MiB cache serves the writer. Directory listing requests metadata. Finder, Quick Look, Spotlight and other applications can independently request content. |
| Edit | Writes commit to a private SQLite journal with full synchronization. File data publishes after an idle interval. A local `fsync` protects the local edit. Check **Synced** for a gateway acknowledgement. |
| Small random save | For in-place edits the client [records written byte ranges](LIVE-MOUNT.md#recovering-small-edits) in the same transaction as the pages. The gateway checks the branch head and rebuilds affected storage chunks. Larger updates, unsupported gateways and saves outside [patch limits](GATEWAY.md) can stream the whole file. |
| Create, move, delete | Directories, metadata changes and changes to published names use conditional operations. An editor's temporary file can replace its target in one upload. Deletions affect everyone on the branch. Windows into history stay read-only. |
| Concurrent changes | A file changed on both machines can result in a sibling named with `(conflict …)`. Check both copies. A racing namespace operation can return a retryable error. The gateway enforces the write branch and subtree. |
| Connection lost | Previously cached bytes and local edits can remain usable. New reads of uncached pages and directory operations can fail. Pending pages are in `~/.astra-fs/Changes`. Reconnect to the same workspace, branch and credential to retry. Keep that directory intact across interrupted saves. |
| Space | Local mode stores the entire object store on this Mac. R2 and external gateways can store remote objects. Reported free space reflects the staging disk. Provider quotas, staging capacity and a default 32 GiB gateway upload limit also apply. |

The private NFSv3 server speaks to the macOS client through a Unix-domain socket. The app passes the credential by pipe. Only the helper talks to the configured HTTPS or loopback gateway. The mount restricts access to this user, disables execution, and rejects devices and setuid behavior. See [permissions and gateway setup](GATEWAY-AUTH.md).

## Scope and recovery

This is a review build. Use a dedicated branch and keep [independent backups](BACKUPS.md). The drive supports regular files and directories. It omits symbolic links. Hard links, distributed locking and cross-machine metadata synchronization are unavailable. Finder tags, resource forks and `.DS_Store` metadata are session-local. Some applications that require a full POSIX filesystem, specialized file locks or Apple metadata may fail. Avoid databases, active VM disks and concurrent in-place editing of a single project file.

Different logical writes can be visible as separate commits. After an uncertain reply the helper checks a bounded first-parent history and evidence for the exact generation before clearing it. An older or unverifiable publication may produce an additional conflict copy. Keep the credential and local journal until pending files have published. Never force eject a busy volume. If the helper reports a busy drive, close the applications using that volume.

An uncertain file save blocks renaming or deleting the affected entry until the client can reconcile its receipt. Wait for sync and check both paths before retrying. An interrupted rename can have taken effect remotely even when the application saw an error. For a regular file, the client follows the move only if a recorded marker, exact before-and-after snapshots and at most eight recent commits establish that the destination stayed intact. It never repeats the uncertain rename. Ambiguous edits can be preserved in conflict copies. Directory moves lack the same recovery evidence. If a later edit appears in a conflict copy, compare it with the destination before removing either one.

Build 9 keeps a pending-save reminder after an incomplete disconnect. Reopen the same workspace, branch and credential to retry. If the helper exits unexpectedly and ejection cannot be confirmed, the app blocks remounting for that session.

If macOS reports an eject in progress, leave the helper open. Close editors, Quick Look previews and Finder windows on this volume. The helper keeps serving any final kernel writes and waits for ejection to finish. On a confirmed mount it also retries if it cannot start the eject command or temporarily cannot read the mount table. A [stalled eject](RESULTS.md#desktop-and-production-limits) occurred during desktop qualification. Save your work on a different volume and follow [Apple’s guidance for a disk that will not eject](https://support.apple.com/guide/mac-help/mchlp1285/mac) if it persists. Avoid another mount over the same path.

For video use an indexed movie with short keyframe spacing. For a slower connection the [Mac player](MAC.md) can open a matching compact viewing copy and show transfer counters. A player or an editor can choose to read an entire file, even on a seekable volume.

## Reproduce on a test Mac

These tests use synthetic files and isolated temporary directories. The mount tests require a regular logged-in macOS user. The desktop and playback tests need the Swift toolchain and FFmpeg.

```sh
python3 -IB mac/Local/test_offline.py
python3 -IB mac/Local/test_restart.py
python3 -IB mac/Drive/test_filesystem.py
python3 -IB mac/Drive/test_rename_recovery.py
python3 -IB mac/Drive/test_eject_recovery.py
python3 -IB mac/Drive/test_nfs.py --mount
python3 -IB mac/Drive/test_mounted.py --mount
python3 -IB mac/Drive/test_drive.py --mount
python3 -IB mac/Drive/test_drive.py --mount --home-mount
python3 -IB mac/Drive/test_seek.py --mount
python3 -IB mac/Drive/test_media_apps.py --mount
python3 -IB mac/Drive/test_handoff.py --mount
```

The [native media test](PLAYBACK.md#regular-files-in-macos) measures an AVPlayer seek, two seconds of playback and a Quick Look thumbnail from separate fresh mounts. The handoff test adds a small patch, a second writer, a remote rename and a partial read using the [File Provider callbacks](FINDER-LOCATIONS.md). It never registers an extension with macOS.

The [old WebDAV bridge](FINDER-WEBDAV.md) is retained for historical and compatibility checks. The desktop uses the live volume.
