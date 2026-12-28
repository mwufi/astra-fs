# Keep Astra FS in the Finder sidebar

The [live Finder drive](../FINDER.md) mounts inside **Astra FS → Files**. Finder bookmarks the local parent. [Qualification](../RESULTS.md#desktop-and-production-limits) includes resolving that bookmark before, during and after an active mount.

## Historical design for the [WebDAV helper](../FINDER-WEBDAV.md)

Keep one private local folder named **Astra FS**. The user adds that folder to Finder Favorites once. Each connected session puts a read-only **Drive** inside it. The Favorite can still open the local folder when the app is closed. Access to remote files requires a connected session.

Apple describes [Finder sidebar items](https://support.apple.com/guide/mac-help/mchl83c9e8b8/mac) as aliases. A temporary mount directory disappears on eject, and the WebDAV port and password change with each session. Keep the local folder itself in place across eject, snapshot changes, app updates and logout. Finder controls whether the alias remains visible. Persistence across OS restarts needs a real login test on each supported release.

## First use

1. Offer **Add to Finder Favorites…** on the welcome screen and in the workspace. Let it work offline. Have the bundled helper prepare the folder with `--prepare-sidebar`, without requesting a token or starting a server.
2. Select the returned local folder using [`NSWorkspace.activateFileViewerSelecting(_:)`](https://developer.apple.com/documentation/appkit/nsworkspace/activatefileviewerselecting%28_%3A%29). Show “In Finder, press **Control–Command–T** or drag the selected **Astra FS** folder to **Favorites**.” [Apple’s keyboard shortcuts](https://support.apple.com/en-us/102650) also list **Option–Command–S** for showing the sidebar. If Favorites is missing, enable an item under Finder Settings → Sidebar.
3. Keep **Open in Finder** separate. Show the active branch or historical revision, the short commit ID, **Read-only** and **Eject**. When disconnected, explain “Open Astra FS and connect to see Drive. Files dropped in the outer folder stay on this Mac.” Use **Show folder again** to repeat setup. Selecting the folder gives the app no confirmation that the user pinned it.
4. To remove the Favorite, drag its icon out of the sidebar. The folder and files stay in place. Ejecting the volume ends access to that snapshot.

## Folder and session lifetime

Use the innermost `Astra FS` in `~/.astra-fs/Sidebar/Astra FS`. NetAuthSysAgent on the test Mac rejected mounting under Application Support. The same signed build succeeded in a private folder under the home directory. Reserve this folder for mount points. Keep local workspace files, credentials, staging and logs outside it. Check ownership, permissions and unexpected links before using it. Never adopt another folder by name, cover existing files with a mount, or recursively delete the parent.

Create a fresh child for each session. A unique child name prevents a delayed `.astrafile` open from resolving an old path against a new revision. Bind link handling to the live helper, its exact mount path and the pinned tree. Keep safe previews enabled. On cleanup, check the mount source and path before ejecting, then remove only the original empty child. Report a busy or orphaned mount and leave it available for manual eject.

## What macOS provides

- Apple marks [shared file list insertion and enumeration](https://developer.apple.com/documentation/coreservices/carbon_core/carbon_core_functions) deprecated. Its [Finder Sync guide](https://developer.apple.com/library/archive/documentation/General/Conceptual/ExtensibilityPG/Finder.html) describes a custom icon for a folder the user adds. Avoid editing Finder preference files, simulating keystrokes or restarting Finder.
- A separate, opt-in **Open at Login** can use [`SMAppService.mainApp`](https://developer.apple.com/documentation/servicemanagement/smappservice/mainapp). [Registration](https://developer.apple.com/documentation/servicemanagement/smappservice/register%28%29) is subject to user approval. Report the [actual status](https://developer.apple.com/documentation/servicemanagement/smappservice/status-swift.property). Restoring a connection requires its own policy for saved credentials, offline startup and explicit ejection.
- For a system-managed sidebar location, Apple demonstrates [registering a File Provider domain](https://developer.apple.com/videos/play/wwdc2021/10182/?time=164). This requires a provider extension, enumeration and content fetching. Keep the native player for predictable movie access. Apple’s [partial fetch API](https://developer.apple.com/documentation/fileprovider/nsfileproviderpartialcontentfetching) permits whole-file requests for coordinated reads and clones.

## Release checks

Use a disposable macOS account and a loopback workspace with synthetic data. Record Finder observations separately from helper tests.

| Exercise | Expected result |
| --- | --- |
| Prepare twice while offline | Same local directory identity each time. No server, credential prompt or automatic Favorite. |
| Pin, mount, eject and switch snapshots | The Favorite still opens the same folder. Only the active drive serves links. A delayed old link fails. A local sentinel survives. |
| Quit, log out and restart with login launch disabled | The Favorite opens the same local folder before Astra starts. Reconnecting restores a working drive without pinning again. |
| Simulate a name collision, busy eject or helper crash | No existing content is hidden or deleted. Recovery identifies the affected mount. |
| Remove the Favorite, then relaunch | Astra respects removal. **Show folder again** still works. |
