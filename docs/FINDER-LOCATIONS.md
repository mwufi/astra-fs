# Astra Locations for macOS

The [standard desktop build](FINDER.md) has a Finder Favorite and an optional offline folder. **Astra Locations** is a separate experimental app for testing an entry directly under Finder’s **Locations** section. It uses [Apple’s replicated File Provider](https://developer.apple.com/documentation/fileprovider/nsfileproviderreplicatedextension). It is a separate installation, requires provisioning and never registers a domain as part of a build or a test.

## What has been verified

The Xcode project builds an Apple silicon and Intel host with an embedded non-UI extension. The headless tests exercise Apple protocol callbacks on Apple silicon against isolated HTTP fixtures, including a real Astra gateway. No signed domain, shared Keychain access, Finder activation, OS eviction or File Provider scheduling has been tested on a provisioned Mac. Do not rely on the extension for the only copy of a project.

From a checkout on macOS with Xcode, Swift 6 and Python 3.10 or newer, run the following.

```sh
python3 -IB mac/Provider/Tests/test_bundle.py
python3 -IB mac/Provider/Tests/test_provider.py
```

The first test builds both architectures with signing disabled and checks the bundled extension, entitlements template, principal class, icon and group identifiers. The second checks indexing, reads, writes and a restart. It uses disposable credentials and an in-memory vault. A separate sync client verifies the resulting files. These tests never invoke the system registration APIs.

A [separate cloud exercise](CLOUD-VIDEO.md#build-11-handoff) ran the callbacks against a worker’s 2.15 GB video. A one-byte request fetched the aligned 4 KiB page above the 2 GiB boundary. A note was renamed and edited by the extension and then by a Linux client. The ordinary Mac volume observed both changes. This exercised application code without activating a signed domain.

## How the extension works

- **Names and identity.** One domain follows one gateway branch. Each regular file and directory has an identifier stored in a private App Group index. The index retains eight snapshots, pages enumerations and honors confirmed local moves. A move performed on another client can appear as a deletion and a new item. The gateway lacks stable per-entry IDs and an incremental tree feed.
- **Reading.** A [partial fetch](https://developer.apple.com/documentation/fileprovider/nsfileproviderpartialcontentfetching) requests only the aligned extent of a pinned file. The extension checks range, size, revision and digest before handing macOS a temporary file with data at its true offset. A nine-byte request crossing an alignment boundary past 3 GiB used 32 KiB. A full-file request reads through the entire object in blocks of at most 2 MiB. Apple can request the whole file when an application uses file coordination or clones it. Check actual usage with the [gateway meter](GATEWAY.md).
- **Saving.** Each mutation checks the current grant and branch head. A simultaneous name and content change uses [a single conditional upload](GATEWAY.md#save-new-bytes-under-a-different-name). A metadata-only rename reuses existing bytes. Editing file contents stages a full replacement. A conflicting save can stay unresolved in macOS. Keep a separate copy before reconciling or removing the connection.
- **Refresh.** The running extension checks the branch head every 20 seconds and backs off to 90 seconds on failure. An update signals the working set. The process can be suspended. Use **Refresh** in the host to request change enumeration. No push service or background daemon is installed.
- **Scope.** A write grant limits changes. Everyone with read access to the workspace can see the full tree. Symlinks are omitted. Case or normalization collisions fail the snapshot. Deleting a nonempty directory is refused. Unsupported attributes remain local. Use dedicated, trusted test data and keep secrets outside the branch.
- **Space.** The full tree is retrieved as metadata on each new revision. The API client bounds each response to 32 MiB. Large namespaces need server-side paging. Apple manages materialization and eviction. The gateway still needs enough durable storage, staging capacity and backups.

## Provision a disposable test

Follow [Apple’s File Provider sample](https://developer.apple.com/documentation/fileprovider/synchronizing-files-using-file-provider-extensions) with your development team. Use two bundle IDs and a dedicated registered [App Group](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.security.application-groups) available to both targets. A registered group can also be a [Keychain access group](https://developer.apple.com/documentation/security/sharing-access-to-keychain-items-among-a-collection-of-apps).

1. Open [AstraLocations.xcodeproj](../mac/Provider/AstraLocations.xcodeproj). Set the project build setting `ASTRA_IDENTIFIER` to the host identifier you control. The extension uses that ID plus `.Provider`. Set `ASTRA_GROUP` to the registered group, which defaults to `group.$(ASTRA_IDENTIFIER)`. Select the same team in both targets and verify their signed entitlements.
2. Build the **AstraLocations** scheme for the Mac. Start **Astra Locations**. If required, enable the File Provider extension in System Settings. Use a disposable [gateway](GATEWAY.md) on HTTPS or loopback and choose a stable port. Give this test a separate write grant for a test branch. Use the secure field for the token. Nothing in this setup requires a public bucket or a long-lived public server.
3. Choose a Finder name, gateway address and branch. Select **Add to Finder**. The host verifies access, loads the tree and saves an account in the local Data Protection Keychain, accessible only when unlocked. The system domain uses a random identifier. Its working index contains names and metadata, with no token or server address.
4. Open **Show in Finder**. Confirm that the location appears, an MP4 has its real name and size, and listing alone has bounded transfer cost. Check a POSIX partial read and a coordinated open separately. Compare before and after meter readings for each.
5. Save a throwaway file, edit and rename it, and check the result on a second machine. Save a conflicting edit, disconnect the network while saving and confirm that neither revision is lost. Check a folder move, a refused nonempty deletion, a relaunch, credential expiry, disk pressure and eviction.
6. **Pause** waits for pending changes before requesting a temporary disconnection. **Resume** reconnects. Before removal, back up any local edits. **Remove from Finder** requests preservation of downloaded data and forgets the local account after successful removal. The gateway keeps its branch. Revoke the test token separately.

A failed receipt or lost database can require manual recovery. There is no automatic migration from a Favorite or between accounts. Test removal and restoration on the target Mac before wider deployment.
