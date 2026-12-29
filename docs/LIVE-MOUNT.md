# Mount a live Astra branch on Linux

Use this client when an agent needs normal file paths and wants to read large remote files on demand. It uses the same branch view, verified range cache, local write journal and publisher as the Mac drive. The Linux adapter exposes them through FUSE 3.

Use the source checkout or the **full Linux distribution**. The small agent kit supports [ordinary folder sync](SYNC.md) and explicit range reads. The live mount also needs `mac/Drive/` from this revision. It does not run a Mac service, connect to an object store or require storage credentials.

## Start the volume

Use a regular Linux account with access to `/dev/fuse`, FUSE 3, `fusermount3`, Python 3.10+ with SQLite and the existing Astra FUSE dependency. Run these commands from the checkout or full distribution.

```sh
python3 -m venv "$HOME/astra-mount-env"
. "$HOME/astra-mount-env/bin/activate"
python3 -m pip install 'mfusepy>=3.2,<4'

export ASTRA_URL=https://astra.internal.example:8443
export ASTRA_TOKEN_FILE=/run/secrets/render-42.token
export ASTRA_BRANCH=render-42
python3 -IB scripts/astra.py access
python3 -IB scripts/astra_mount.py "$HOME/Astra"
```

The branch must already exist. Override `ASTRA_BRANCH` with `--branch NAME`. The default is `main`. With `--read-only`, a viewer can follow a branch without opening a writer's journal. A writable session requires a token permitted to publish on that branch. Every valid token can read the whole workspace. Scope writes to the smallest necessary subtree. If the grant covers `videos`, the writable path is `$HOME/Astra/videos`. Parents above the grant must already exist.

Keep the bearer file outside the mount. Use a single regular file owned by this account with mode 0400 or 0600. The mountpoint must be new or empty, owned by this account and mode 0700. Its parent must exist and protect against replacement by other users. Use physical paths without symlinks. The client refuses root, an existing mount and a directory containing even hidden files. Mount options exclude other users, device files, set-ID programs and direct execution.

The command stays in the foreground and prints one JSON line when the volume starts. The line includes `mountpoint`, `branch`, the starting `commit`, `writable` and any pending writes. A branch can advance after this message. From a second shell, work with the files under the mountpoint. For example, the following reads a single MiB at offset 1 GiB from a sufficiently large movie.

```sh
python3 -IB - "$HOME/Astra/videos/shot.mp4" <<'PY'
import os, sys
with open(sys.argv[1], "rb", buffering=0) as movie:
    excerpt = os.pread(movie.fileno(), 1 << 20, 1 << 30)
    print(len(excerpt))
PY
```

## Reads, writes and conflicts

- The mount loads the branch metadata tree and checks for newer commits in the background. File bytes arrive in verified 128 KiB pages with adjacent misses combined up to 1 MiB. The shared engine budgets 32 MiB for read pages and 8 MiB for publication reads. Metadata, transient buffers and dirty pages use separate space. A repeated seek can hit memory. An application that scans an entire file can still download it all.
- FUSE direct I/O avoids stale kernel file data. Applications that require shared memory mapping, execution from the volume, links or complete POSIX semantics should use ordinary local files. The mount hides stored symlinks and reserves Finder sidecar names. It supports regular files, directories, append, truncate, permission changes and rename including no-replace. Exchange rename is unsupported.
- Writes become visible to other handles immediately. Linux buffers up to 256 writes or 1 MiB of payload for one file, whichever limit comes first. Overlapping writes count toward both limits. The latest write wins on each byte. Switching files for a write, changing metadata or names, and background refresh can commit a batch early.
- A partial overwrite can complete offline. Reading just the overwritten bytes works without a gateway request. Reading across untouched gaps can require the original pinned bytes. A failed local barrier keeps the batch in memory for retry while the mount process is alive.
- **Successful `fsync`, `fdatasync` and close flush the file to the private local SQLite journal.** Check for errors on both sync and close. Ordinary writes still in memory can be lost if the mount process crashes. Use `O_SYNC` or `O_DSYNC` for a local commit on every write.
- Stable edits publish asynchronously, one file at a time. Directory operations and changes to clean metadata can require an immediate gateway request. Modified regions can use the gateway's bounded patch operation when available. Other saves may transfer the whole logical file.
- A changed remote file with an outstanding local edit keeps its original name. The drive preserves the edit beside it with a conflict suffix when possible. Inspect both versions. If a clean open handle encounters a replacement or removal, an operation can return `ESTALE`. Reopen the path and compare versions before retrying a write. Use the [agent CLI](CLOUD-CLI.md) to check the remote head and published files before handing work to another machine.
- When a regular-file rename reply is lost, the client can follow a proven move through up to eight recent commits. It checks the exact tree transition and subsequent versions. Concurrent replacements, directory moves or a longer history can require manual reconciliation. Compare the destination and any conflict copies before cleanup.
- During an outage, cached bytes and journaled writes can remain available. Reading a missing page or applying an online operation can fail. The client retries publication. Keep adequate local disk space for dirty data. `df` reports the filesystem holding the journal. Remote limits and quotas are separate.

## Unmount and recover

Close applications and move every shell outside the mountpoint. Run this in another shell.

```sh
fusermount3 -u "$HOME/Astra"
```

Wait for the foreground command to exit. It attempts to finish pending publications for up to 15 seconds. Exit 0 means the journal drained. Exit 2 means the final save status is uncertain. A mount or configuration failure exits 1. If the mount is busy, close the remaining files and retry the normal unmount.

The default state directory is `$XDG_STATE_HOME/astra-mount` or `~/.local/state/astra-mount`. Override with `--state-dir DIR` or `ASTRA_MOUNT_STATE_DIR`. Keep it private, durable and separate from the mountpoint. Each writable journal is bound to the gateway origin, branch and credential. Only one running process may hold it.

After an interrupted session, preserve this directory. If a disconnected mount remains, unmount it normally first. Rerun the same command with the same origin, branch, token and state. A different credential or a changed tunnel port selects a different journal. Before retiring an agent or rotating its token, confirm publication and retain a backup of pending work. Never erase a journal to clear an error.

## Recovering small edits

The shared drive journal stores changed byte ranges and the identity of the immutable file beneath them. A local sync writes those ranges and their metadata in one SQLite transaction. A crash before that transaction commits can lose buffered Linux writes. A failed write or local barrier must be retried before the process exits.

During publication the gateway can reconstruct a changed chunk from a bounded patch. A fragmented edit, a different base, or an oversized patch can require a full upload. A successful local sync alone gives no assurance that another computer can see the edit. Confirm the published branch before moving work to another machine.

A generation number distinguishes bytes being published from later writes. The client checks a receipt or verifies patch evidence before retiring an uncertain save. An older full-page journal upgrades on mutation. Keep a complete copy of its state directory before changing versions. Older clients cannot interpret pending sparse edits.

Run `python3 -IB mac/Local/test_restart.py` to interrupt a packaged client and reopen it after a gateway restart. Run `python3 -IB mac/Drive/test_filesystem.py` for legacy journal handling, partial pages, an interrupted range update, conflicts and truncation.

## Test on one host

`python3 -IB tests/test_astra_live.py` tests write combining, injected failures and abrupt process exits against temporary SQLite journals. `python3 -IB tests/test_astra_mount.py` runs the adapter over a disposable loopback gateway. For two real FUSE mounts with a built native Linux executable, use this command as a regular account.

```sh
DRIFT_BIN="$PWD/drift" DRIFT_TEST_FUSE=1 python3 -IB tests/test_astra_mount.py
```

The kernel tests exchange a file with an independent sync client, enforce the write grant, verify a final save after unmount and check a viewer's late seek. Two 17-byte reads crossing the 8 MiB boundary of a 9 MiB fixture must produce one HTTP range response carrying 262,144 verified payload bytes in total. That measures gateway responses. Storage reads and protocol overhead are separate.

## Measure the live write path

The Linux file agent runs `scripts/astra_mount.py` with the write combiner in `bridges/astra_live.py`. The separate `bridges/mount.py` command serves pinned snapshots. To measure an existing live mount, set `WRITABLE_DIR` to a disposable directory inside its write grant. The benchmark creates and removes unique files there. On a live branch this can create commits. Use the same command on each comparison filesystem.

```sh
python3 -IB tests/bench_astra_mount.py --mountpoint "${WRITABLE_DIR:?}" --writes 512 --size 4096 --repeat 3
```

Omit `--mountpoint` to time the Linux callbacks and SQLite alone. Each JSON line times 512 writes, a dirty read, the listed syncs and close. The benchmark also reopens and verifies all bytes outside the timer. Neither mode waits for remote publication.

### Earlier local adapter results

These are medians of three trials per version on arm64 macOS 27.3.1, Python 3.12.8 and SQLite 3.45.3 with full synchronization. The same harness ran against the adapter at `52441c9` and the page-based combiner at `e240517`, reversing their order in the second pair. Each trial used a fresh journal and 512 × 4 KiB writes. The overlap workload uses seeded random offsets in a 512 KiB window. All dirty reads and reopen checks passed. These timings exclude the Linux kernel, gateway and publisher.

| Write pattern | Local barrier | Journal writes before → after | Before (ms) | After (ms) |
| --- | --- | ---: | ---: | ---: |
| Adjacent | Close only | 512 → 2 | 2,765 | 16.9 |
| Adjacent | Every 32 writes | 512 → 16 | 3,958 | 76.9 |
| Overlapping | Every 32 writes | 512 → 16 | 4,731 | 200.3 |
| Adjacent | Every write | 512 → 512 | 3,718 | 2,744 |

Combining shifts work to the barrier. Median close time for the first row rose from 0.012 to 6.9 ms. With a sync after every write there is no combining. Those trials varied from 2.69 to 4.67 seconds before and 2.62 to 5.14 seconds after, so the control shows no reliable speedup.
