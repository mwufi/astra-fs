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

## Optional offline sync

The full desktop bundle includes `offline.py` and the portable [sync engine](../../docs/SYNC.md). The app supplies a scoped selection and token through a private pipe. The helper binds one local folder to that selection. Its records reside separately under `~/.astra-fs/Offline`. The helper stops with the workspace, leaving the selected copies on disk. See [Finder setup](../../docs/FINDER.md#keep-an-offline-working-copy).

Run `python3 -IB mac/Local/test_offline.py` on a Mac with Swift. The tests use a new temporary home and their own gateway. A headless desktop opens a folder with a four-byte note and a file above the incoming limit, checks the download count, pauses, edits, resumes and switches branches. No mount is needed.

## What persists

A new workspace starts with one `main` commit containing `Getting Started.md`, `Movies` and `Projects`. A bundled `Tide.mp4` is copied into `Movies` only at initialization. Setup builds a complete sibling directory before publishing it by rename. A competing first launch cannot replace a populated home. The helper rejects unknown nonempty homes and missing credentials or branch heads. Preserve a damaged home for recovery.

A private home requires a local POSIX filesystem and owner-only access. Keep `objects`, `state`, `access` and the `.astra-local` marker together. The access directory contains the agent and viewer credentials, the authentication policy and the temporary port file. Back up the full directory while the helper is stopped and protect backups as credentials. Case-insensitive Mac volumes can treat branch names that differ only in case as the same branch.

Run `python3 -B mac/Local/test_local.py` to check the packaged process, competing launches, range reads, real multipart CLI publication, persistence, damaged state, permissions and shutdown behavior using disposable directories. The test never opens the app's normal home.

Run `python3 -IB mac/Local/test_restart.py` to interrupt a packaged drive client during a save, terminate its disposable gateway, then reopen the same workspace on a different loopback port. It verifies the complete bytes, conflicting edits, published name and upload counter after recovery. It uses an isolated journal with no kernel mounts. These cases test process exit. Physical device loss and power failure need separate recovery tests.
