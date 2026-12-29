# Astra FS in Finder

Astra FS 0.7 mounts a branch inside the **Astra FS** Favorite in Finder. Open the disk inside that folder. Finder can label the disk **Astra FS** even though its path ends in `Files`. Files keep their original names, extensions and byte sizes. Open a movie in QuickTime, save a document from an editor or copy a folder from Finder. Every application chooses which bytes to read. The volume can serve a small seek without materializing an entire movie.

## Choose which files to keep on this Mac

| What you need | Choose |
| --- | --- |
| See the entire branch and read an excerpt of a large file | **Finder drive…** opens an on-demand volume. A stalled macOS eject is still a [known risk](#scope-and-recovery). |
| Edit a selected directory while disconnected | **Offline folder…** keeps ordinary copies in **Astra Offline**. It works without a mount. |
| Check a movie at a timestamp with transfer counters | Use the [built-in player](MAC.md#playback-and-transfer-limits). |

### Keep an offline working copy

1. Open the workspace. If automatic mounting is enabled, **Open without mounting the drive** skips it for this session.
2. Under **All files**, navigate to a folder on a writable branch. Choose **Offline folder…**. Check the branch, path and estimated size before starting. Only one folder can sync at a time.
3. The default incoming limit is 32 MiB per file. The other choices are 256 MiB, 1 GiB and **No size limit**. **Start sync** downloads eligible files and checks for subsequent changes roughly every three seconds while connected. Filenames such as dotfiles, credentials and editor backups are excluded. The size is an upper estimate for the current contents. Later additions need more space. Limits apply to incoming files individually. They leave deferred files absent or keep a previous local version until you raise the limit.
4. Choose **Show in Finder** to work directly with the files. **Pin in Finder…** selects **Astra Offline**. Press **Control–Command–T** to pin it to Favorites. The folder and its files remain on the Mac after you quit.
5. Edits, renames and deletions propagate both ways. **Pause sync** first if you want to stop sharing new changes. Switching branches, visiting a snapshot and closing the workspace also pause sync. To resume, reopen the same workspace and folder with the same credential, review your settings and choose **Start sync** again. An edit made just before pausing may publish on the next pass.

For applications that keep a document open and write to it in place, pause folder sync before editing and close the file before resuming. A remote replacement can leave an editor writing to the previous inode. An editor that saves a new file and renames it into place avoids this hazard.

The [folder client](SYNC.md) binds the copy and its private state to this location, gateway, branch, credential and subdirectory. Keep both under `~/.astra-fs/Offline`. The personal workspace can change its loopback port across launches. A different remote origin, token or selected folder creates a separate copy. Avoid overlapping copies. If a peer removes or renames the selected root, sync pauses and the local copy stays in place. Compare both trees before reconnecting. If a peer removes an individual tracked file, the deletion still propagates.

### Connect and pin the on-demand drive

If the app already shows **Synced**, use the disk icon labeled **Open in Finder**. It opens the mounted branch directly. From the pinned folder, open the disk inside it before dragging files in.

1. [Install the full Mac build](MAC-BUILD.md) and Python 3.10 or later with SQLite. Open a [private R2 profile](PRIVATE-R2.md), a local workspace or the same gateway and branch as an agent.
2. Choose **Finder drive…**. Confirm the workspace and write access. Choose **Pin in Finder…** to select the persistent location, then **Control–Command–T** to add it under Favorites. For local and saved R2 workspaces you can enable **Mount automatically when I open this workspace**.
3. Choose **Open in Finder** to go straight to the mounted **Files** folder. From Favorites, choose **Astra FS** and open the disk inside it. Its displayed name can be **Astra FS** or **Files**. Only changes **inside Files while connected** sync. Dropping something next to Files saves it on your Mac and can prevent a later connection. While connected, right-click a file in the app and choose **Show in Finder** to select it by name. When disconnected, Files contains a reconnect action. Move any unexpected local files to safety before reconnecting.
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
