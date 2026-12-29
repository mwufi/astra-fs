# A Finder drive and cloud agents on private R2

The Mac and an authorized Linux worker can reach the same private Cloudflare R2 prefix independently. A Mac helper serves Finder and the player on loopback. It also keeps a local write journal. A cloud worker reads and publishes directly to R2, including while the Mac sleeps. Direct access needs no public bucket, inbound connection to the Mac or monthly server rental.

![Astra reads one frame from a large R2 object](benchmarks/r2-mac-paired.svg)

[Astra sign-in](../service/README.md) is optional. Its Worker has no R2 binding. On this Mac the saved R2 profile authorizes storage separately.

## Set up the drive

1. On Apple Silicon with macOS 15 or newer, [build and install](MAC-BUILD.md) with `--with-r2 --with-blood --with-finder`. Install Python 3.10+ with SQLite at a supported system location. Open **Astra FS → Cloudflare R2**.
2. If the profile is already under **Saved R2 workspaces**, choose **Open**. An existing branch needs no initialization. To set up a new private bucket, keep public access off and create an [R2 S3 access key with Object Read & Write permission](https://developers.cloudflare.com/r2/api/tokens/) scoped to the chosen bucket. Use a dedicated bucket for each trust boundary.
3. Enter the account ID or S3 API endpoint, bucket and a dedicated prefix such as `astra`. Use the access key ID and secret access key in the Mac form. Keep them out of chat, shell history and projects. Saving the key in the login Keychain enables reconnection and temporary agent grants.
4. Only for a new workspace, enable **Create a workspace in an empty prefix**. The helper checks that it can list the prefix and that the result is empty, then creates `main` conditionally. It will stop on existing objects, a denied list or an ambiguous response. Connecting to an existing workspace reads its head.
5. Choose **Finder drive… → Open in Finder**. Enable automatic mounting if you want the drive on every connection to this saved workspace. For a permanent shortcut, choose **Finder drive… → Pin Astra FS…** and press **Control–Command–T** in Finder with **Astra FS** selected. The Favorite stays local. Open the disk inside it to reach the files. Things beside the disk stay on the Mac. [Finder details](FINDER.md#connect-and-pin-the-on-demand-drive)

Wait for **Synced** before closing the Mac or relying on another machine to see an edit. A local sync can complete before the branch advances. If an application is actively writing a file, close it before switching branches. Check for conflicts and retry only after checking the published revision.

## Move a folder in stages

Start with a quiet, backed-up folder. Stop package installs and build tools. Review hidden files including `.env`, `.npmrc` and private keys. A whole project can include unrelated secrets.

1. Choose **Copy Folder to Workspace…** and select a directory such as `node_modules`. Set an unused workspace path such as `Projects/demo/node_modules`.
2. Choose **Review Folder**. Check the destination, counts and size. **Copy and Verify** rechecks the reviewed manifest, writes immutable packs and advances one branch conditionally. Verification reads the selected content back from the origin. Keep the commit ID.
3. Select the folder at the published revision, choose **Restore Folder to Mac…** and restore to a **new** local location. Check the file contents, link targets and project behavior from that destination.
4. Keep an independent backup. The original remains where it was. Space becomes available only when you decide to retire a local copy. Deleting an item **in the mounted disk** publishes a deletion to the branch. Old versions can still retain storage.

For a package tree, relative `.bin` links and executable modes survive. The private mount has `noexec` enabled. Read-only module resolution works for ordinary JavaScript and JSON with suitable permissions. Restore locally before running installs, scripts or native builds. External links, live caches and databases need special care. Import does not redirect an application's original paths. Read [what is preserved and what is excluded](NODE-MODULES.md#what-survives) before depending on a restore.

A [Mac restore test](benchmarks/r2-mac-folder.json) checked a generated 10,005-file dependency tree and a relative executable link in a private test prefix. An archive cannot reproduce all macOS metadata. Read the [folder fidelity limits](FOLDER-FIDELITY.md) before importing. Keep active build directories local.

## Give a trusted worker one command

On a trusted agent with a matching checkout, [build `drift`](../README.md#build-and-run) at the repository root. Use a Python environment with the pinned SDK, for example from `~/astra-fs` on the agent.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r mac/Local/r2-requirements.txt
./drift --version
```

On the Mac, **Workspace details → Connect a cloud agent…** shows an SSH example. The following variant uses that virtual environment. Choose an SSH host you control with its host key verified. Substitute the profile ID from the listing and your SSH destination. The ID identifies the profile and conveys no access on its own.

```sh
grant="/Applications/Astra FS.app/Contents/Helpers/astra-grant"
"$grant" --list
profile=YOUR_SAVED_PROFILE_ID
worker=YOUR_SSH_DESTINATION
"$grant" "$profile" | ssh -T "$worker" 'cd astra-fs && .venv/bin/python -IB scripts/astra_r2.py -- ls main'
```

The [grant helper](../mac/Agent/Grant.swift) writes only to a pipe. It defaults to a 15-minute read session for the entire prefix including history. It accepts `--seconds` from 60 through 3600. The [runner](../scripts/astra_r2.py) consumes the grant from stdin and starts a single native command. The long-lived key stays on the Mac. Use a new pipe for each command. Keep terminal tracing disabled and use no output logger between these processes.

For a reproducible worker task, capture the immutable ID on the worker **before** editing and fetch the selected inputs to a new directory.

```sh
"$grant" "$profile" | ssh -T "$worker" 'set -e
  cd astra-fs
  umask 077
  mkdir ../shot-job
  .venv/bin/python -IB scripts/astra_r2.py -- head main > ../shot-job/base'
"$grant" "$profile" | ssh -T "$worker" 'set -e
  cd astra-fs
  .venv/bin/python -IB scripts/astra_r2.py -- checkout "$(cat ../shot-job/base)" ../shot-job/input --only Projects/demo'
```

Have the worker render into a new directory `~/shot-job/output`, then close the files. Publish that directory at a new path. The extended expiry here allows time for large uploads.

```sh
"$grant" "$profile" --write --seconds 3600 | ssh -T "$worker" 'set -e
  cd astra-fs
  .venv/bin/python -IB scripts/astra_r2.py -- import ../shot-job/output Renders/shot-001 --base "$(cat ../shot-job/base)"'
```

Use `replace PATH LOCAL_FILE --base ID` for a single **existing** regular file. A stale base returns a conflict. Review intervening changes before preparing a new edit. An interrupted publication can have reached R2 already. Check `head main` and `ls main` before retrying. Avoid `push` for a partial checkout because it describes a complete tree. Refresh the Mac with **⌘R** or wait for the drive to refresh.

**A direct writer is trusted across the prefix.** The [temporary credentials](https://developers.cloudflare.com/r2/api/s3/temporary-credentials/) allow `GetObject` and `HeadObject`, plus `PutObject` for a write session. They exclude bucket listing and deletion. Listing the Astra tree via `ls main` reads metadata objects. Listing all branches or running a full bucket inventory requires separate privileges. A writer with the raw grant can replace objects or branch heads outside the usual conditional workflow. Use a [private gateway](GATEWAY-OPS.md) for independently enforced write policies, centralized revocation or always-available clients. Use separate stores for separate read audiences.

## What consumes bandwidth and space

The local helper checks pinned metadata and fetches verified frames for reads. Folder verification, restoration and explicit downloads deliberately read the selected content. Finder, Quick Look and other applications decide how much to request. An indexed movie with nearby keyframes works well for seeking.

- **Read from R2** in the sidebar totals [response bytes](GATEWAY.md#direct-r2-download-counters) consumed by this Mac’s helper since connection. Select it for the data pack and metadata breakdown. It includes startup, listings and repeat reads from all clients sharing that helper, including Finder and the player. It excludes uploads, separate folder jobs, other devices and protocol overhead.
- The **player** reports unique verified coverage for the selected quality. Open its information button for requested, received, repeated and unverified bytes. The data delivered to the player overlaps with the helper's R2 reads. Adding the two totals overcounts transfers.
- Keep free Mac space for dirty edits, local staging, offline copies and restores. Capacity and cost depend on stored versions, storage class and operation counts. Check [Cloudflare's current R2 pricing](https://developers.cloudflare.com/r2/pricing/). R2 Standard has storage and operation charges beyond its included allowances. Repeated reads and old versions can have a cost.

The [paired movie measurements](benchmarks/r2-mac-paired.json) used the same immutable 2,154,238,612-byte render. Each attempt started a fresh helper and player. After connection and directory loading, a seek to 145.84 seconds read three pack ranges on the new build. The player verified 1,441,792 bytes. The helper consumed 2,327,958 bytes including metadata. The cloud upload and [independent full recovery](benchmarks/r2-mac-seek.json) each took over nine minutes. The seek test measures the user viewing a segment, separately from those full transfers.
