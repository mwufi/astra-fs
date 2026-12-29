# Personal workspace for Astra FS on macOS

This optional helper runs a private gateway on the same Mac as the app. It uses the Python reference codec, an ordinary local directory and the same snapshot format, range protocol and agent CLI as a remote workspace. Files, retained versions and unfinished uploads occupy local disk space. Nothing is automatically synchronized to a cloud account.

## Bundle the helper

The build wrapper can include the workspace with `mac/build.sh --with-workspace`. To assemble the resources independently in a private staging directory, run the following from the repository root.

```sh
stage="$(mktemp -d)"
dest="$stage/Workspace"
bash mac/Local/package.sh "$dest"
python3 scripts/media_lab/sample.py "$dest/Tide.mp4"
```

The sample generation step requires FFmpeg at build time and can be omitted when testing the helper alone. Package only a trusted checkout. The script requires an absent or empty destination and copies an explicit list of Python modules. It creates empty package markers to keep imports local. The app builder supplies the license, sample and signature separately. Finish writing resources before signing the app.

## Optional private R2 workspace

`mac/build.sh --with-r2` includes the local workspace and a separate R2 helper. The build installs hash-pinned, pure Python wheels under `Workspace/SDK`, with licenses and notices in each distribution’s `.dist-info` directory. The app uses an installed Python 3.10+ interpreter and needs no runtime package installation. To prefetch dependencies on a connected build machine and then assemble the bundle offline, run these commands from the repository root.

```sh
wheels="$(mktemp -d)"
python3 -IB -m pip download --only-binary=:all: --require-hashes \
    --dest "$wheels" -r mac/Local/r2-requirements.txt
ASTRA_R2_WHEELS="$wheels" mac/build.sh --universal --with-finder --with-r2
```

The desktop launches `python3 -ISB Workspace/r2.py --home PROFILE` with a private stdin pipe. One newline-terminated JSON object supplies the Cloudflare S3 HTTPS endpoint, bucket, prefix, access key ID, secret access key, optional session token and an explicit initialization flag. The helper uses a process-local SDK session, ignores inherited AWS settings and writes only local gateway credentials under `PROFILE/access`. The profile binds its upload state to one endpoint, bucket and prefix. Keep that directory private. Use a dedicated prefix in an existing private bucket. Creation checks that it is empty before publishing the first branch with a conditional write. Reconnect with creation disabled, including after a lost confirmation. Preserve the workspace and the local source if the outcome is uncertain.

On success the helper returns one line with the loopback port and stays alive while the parent holds stdin open. The authenticated [gateway meter](../../docs/GATEWAY.md#direct-r2-download-counters) reports downloads across that process.

The desktop adds `--report-reads` to receive the same numeric `r2` counters on its private stdout pipe after the port line. The helper sends changed totals as one JSON line at most every two seconds from its existing service loop. A full pipe delays the update until the next opportunity. File operations never wait on the meter.

For a folder action, a separate `--folder` invocation takes the connection object with initialization disabled, followed by a second JSON line describing the action. It requires a previously connected profile and sends progress records followed by one result or error. It leaves the gateway’s staging ledger alone. SIGINT and SIGTERM request cooperative cancellation. Check the branch before retrying an interrupted publication.

To test without a Cloudflare account, use a Python environment with Moto’s server dependencies and boto3. `DRIFT_TEST_MOTO=1 python3 -IB mac/Local/test_r2.py` builds a disposable bundle and runs it against a loopback emulator with synthetic credentials. Set `ASTRA_R2_WHEELS` to the prefetched directory for offline packaging. Only the test launcher permits loopback S3 endpoints.

## Launch from the app

Use a trusted Python 3.10+ installation with SQLite support. The app bundle supplies the workspace source. No Python package downloads, FUSE drivers, server credentials or network connection are needed. Verify the interpreter version first because Apple's command line tools can supply an older Python.

```sh
local_home="$HOME/Library/Application Support/Astra FS/Local"
python3 -I -B "$dest/local.py" --home "$local_home"
```

Pass the arguments directly to the Python process and give it a private stdin pipe. Retain the parent's write end throughout the session. Read one newline-terminated JSON object from stdout, for example `{"port": 54321}`. The helper listens only on `127.0.0.1`. Use the returned port and read the trimmed credential from `$local_home/access/agent.token`. Pass the token in the Authorization header. The app can discard the process output after the readiness line. Startup errors produce a nonzero exit and a fixed diagnostic on stderr.

Closing the stdin pipe or sending SIGINT or SIGTERM stops the listener and disconnects idle HTTP sessions. The server waits for active storage operations to finish before releasing the workspace lock. Wait for the old process to exit before reopening the same home. Use a new connection after every launch.

## Try a local agent

Keep the helper running. In a second terminal, set `dest` to the staged Workspace directory or the installed app's `Contents/Resources/Workspace` directory. Then run the following.

```sh
local_home="$HOME/Library/Application Support/Astra FS/Local"
export ASTRA_URL="http://127.0.0.1:$(cat "$local_home/access/port")"
export ASTRA_TOKEN_FILE="$local_home/access/agent.token"
python3 -I -B "$dest/scripts/astra.py" ls
python3 -I -B "$dest/scripts/astra.py" get "Getting Started.md" --offset 0 --length 64
```

Use the port only while the app is connected to this local workspace. A forced termination can leave an obsolete port file until the next launch. The agent token allows reading, writing and creating branches across this workspace. Keep it private. A cloud agent needs a separate, remotely reachable gateway.

## Working folder sync

The full desktop bundle includes `offline.py` and the portable [sync engine](../../docs/SYNC.md). The app supplies a scoped selection and token through a private pipe. The helper binds one local folder to that selection. Its records reside separately under `~/.astra-fs/Offline`. The helper stays open when the app window closes. The app sends a one-byte wakeup after local file events through the same private pipe. When the recursive watcher confirms startup the helper can skip up to three successive scans on an unchanged branch. It still checks access, root identity, recovery and head on each poll. A change, failed pass or lost watcher restores full scans. The helper compares both trees periodically even without a signal and stops with the workspace, leaving the copies on disk. See [Finder setup](../../docs/FINDER.md#keep-an-offline-working-copy).

Local, writable APFS state uses SQLite WAL and `synchronous=FULL`. Use the SQLite backup API for an active ledger. Copying only its main file may omit committed data. Reopening with the CLI in rollback mode lets SQLite recover and checkpoint a valid local WAL. macOS also checks `AT_NODELETEBUSY` on a private throwaway file before enabling guarded replacement.

Run `python3 -IB mac/Local/test_offline.py` on a Mac with Swift. The tests use a new temporary home and their own gateway. A headless desktop opens a folder with a four-byte note and a file above the incoming limit, checks the download count, pauses, edits, resumes and switches branches. No mount is needed.

## What persists

A new workspace starts with one `main` commit containing `Getting Started.md`, `Movies` and `Projects`. A bundled `Tide.mp4` is copied into `Movies` only at initialization. Setup builds a complete sibling directory before publishing it by rename. A competing first launch cannot replace a populated home. The helper rejects unknown nonempty homes and missing credentials or branch heads. Preserve a damaged home for recovery.

A private home requires a local POSIX filesystem and owner-only access. Keep `objects`, `state`, `access` and the `.astra-local` marker together. The access directory contains the agent and viewer credentials, the authentication policy and the temporary port file. Back up the full directory while the helper is stopped and protect backups as credentials. Case-insensitive Mac volumes can treat branch names that differ only in case as the same branch.

Run `python3 -B mac/Local/test_local.py` to check the packaged process, competing launches, range reads, real multipart CLI publication, persistence, damaged state, permissions and shutdown behavior using disposable directories. The test never opens the app's normal home.

Run `python3 -IB mac/Local/test_restart.py` to interrupt a packaged drive client during a save, terminate its disposable gateway, then reopen the same workspace on a different loopback port. It verifies the complete bytes, conflicting edits, published name and upload counter after recovery. It uses an isolated journal with no kernel mounts. These cases test process exit. Physical device loss and power failure need separate recovery tests.
