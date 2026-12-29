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

## Choose a branch or a fixed commit

Use a branch to exchange edits. Even with `--read-only`, a branch still polls for updates. For a repeatable build or video review, use the settings above to mount one commit at a separate empty location.

```sh
pin=$(python3 -IB scripts/astra.py head) &&
    python3 -IB scripts/astra_mount.py "$HOME/Astra-review" --read-only --pin "$pin"
```

`--pin` requires a full 64-character lowercase hexadecimal commit ID and `--read-only`. Omit `--branch`. The startup JSON reports a null branch. Only a pinned mount allows 60 seconds of kernel caching for attributes, names and negative lookups. Live branches set those timeouts to zero. A pin still needs gateway access for uncached bytes.

For a scan of many small files, add `--preload-small` to `--read-only --pin "$pin"` and enable [small-file batches](GATEWAY.md#optional-small-file-batches) on the gateway. The mount tries one sorted batch of up to 2,048 nonempty files of at most 16 KiB each, within 1 MiB of data and 256 KiB of request JSON. Other files use ordinary pinned reads. If the gateway explicitly reports an unsupported layout for this selection, the whole mount uses ordinary pinned reads. A missing capability, invalid reply or storage error stops startup.

- **Git worktrees.** Keep the index, refs and objects in a [separate local Git directory](benchmarks/monorepo-ed66df8.md) per worktree. A mounted `.git` has failed during commit and the sparse export client reserves that name. On a writable mount, switching Git branches can publish checkout changes to the same Astra branch. A Git commit alone gives no guarantee that peers can see them. Prefer [local sparse worktrees](../examples/agent-worktree/README.md) for active builds.
- **Video.** Pin the reviewed media and project together. Give each mutable project one editor and keep the editing database, indexes and scratch files local. The [movie handoff](../examples/video-team/README.md) checked individual frames across a merge using a native reader and a sample playlist. Test sustained playback and locking in your own editor. A player can scan the entire file.

## Reads, writes and conflicts

- The mount loads the metadata tree and requests file bytes on demand. It combines adjacent 128 KiB page misses up to 1 MiB. If the gateway advertises `small_ranges`, a seek past byte zero can fetch just the requested bytes for a read of up to 16 KiB within one page of a file larger than 128 KiB. A second miss in the page can fill it. The cache budgets 32 MiB for reads and 8 MiB for publication reads. Metadata, transient buffers and dirty pages use separate space. Gateway response bytes can differ from [storage reads](PATCHES.md).
- FUSE uses direct I/O. The adapter supports regular files, directories, append, truncate, permission and modification time changes, and rename including no-replace. It exposes validated relative symlinks and checks new targets against the write scope. Finder sidecar names are reserved. Use local files for shared memory mapping, direct execution, hard links or exchange rename.
- Writes become visible to other handles on the same mount immediately. Linux buffers up to 256 writes or 1 MiB of payload for one file, whichever limit comes first. Overlapping writes count toward both limits. The latest write wins on each byte. Switching files for a write, changing metadata or names, and background refresh can commit a batch early.
- A partial overwrite can complete offline. Reading just the overwritten bytes works without a gateway request. Reading across untouched gaps can require the original pinned bytes. A failed local barrier keeps the batch in memory for retry while the mount process is alive.
- **For a linked regular file, successful `fsync`, `fdatasync` and close flush pending writes to the private local SQLite journal.** Check for errors on both sync and close. Ordinary writes still in memory can be lost if the mount process crashes. Use `O_SYNC` or `O_DSYNC` for a local commit on every write.
- When a local unlink or rename displaces an open regular file, its old handles can share [private scratch space](../bridges/linux_handles.py) for modified pages, capped at 256 MiB per mount. Syncing those pages cannot publish them or recover them after the last close or process exit.
- Stable edits publish asynchronously, one file at a time. Directory operations and changes to clean metadata can require an immediate gateway request. Modified regions can use the gateway's bounded patch operation when available. Other saves may transfer the whole logical file.
- During an outage, cached bytes and journaled writes can remain available. Reading a missing page or applying an online operation can fail. The client retries publication. Keep adequate local disk space for dirty data. `df` reports the filesystem holding the journal. Remote limits and quotas are separate.

### When a peer changes a file

For regular files, the [0.7.2 drive](../mac/Drive/filesystem.py) compares the kind and `content_id` at each path. A matching name, timestamp and byte sequence can hide a deletion and recreation. V1 has no durable file generation. A replacement with the same kind and content ID in a single commit can still look unchanged.

On a new head, an ordinary refresh needs only the head and tree if the gateway confirms that the previous commit is its first parent. Otherwise the drive checks up to **32 first-parent steps** back to the previous view. On journal reopen it checks existing-file drafts against their recorded commits. These checks read intermediate tree metadata without fetching file bodies.

- A missing path or changed content ID in an intermediate tree breaks continuity even if the original bytes return. The check also fails closed for unresolved paths if it cannot reach the prior commit within 32 steps. Even unrelated commits can therefore invalidate unchanged handles.
- After refresh, an old clean handle can return `ESTALE`. Reopen the path and compare versions before retrying. The drive keeps the peer's version at its path and moves an outstanding edit to a conflict name when possible. An open writer can continue editing that copy. Inspect both files and use the [agent CLI](CLOUD-CLI.md) to confirm publication.
- If a [history request fails](../tests/test_collaborative_edits.py), the refresh stops with the previous view and pending drafts intact. Preserve the journal and retry with the same credentials.

In a loopback test with the 0.7.2 native helper and Linux adapter on macOS, a peer created 32 directories in separate commits. A refresh preserved a clean handle and a draft on separate clients. Two other clients waited for a 33rd commit. The clean read returned `ESTALE` and the draft moved to a conflict copy. Each of those refreshes made 32 log requests and fetched 33 metadata trees including the new head.

A lost regular-file rename reply has a separate [eight-commit check](../mac/Drive/test_rename_recovery.py). The client follows only a proven tree transition whose endpoints stayed intact. A directory move, merge or longer gap can require manual reconciliation. Confirm the destination and any conflict copies before cleanup.

## Unmount and recover

Close applications and move every shell outside the mountpoint. Run this in another shell.

```sh
fusermount3 -u "$HOME/Astra"
```

Wait for the foreground command to exit. It attempts to finish pending publications for up to 15 seconds. Exit 0 means the journal drained. Exit 2 means the final save status is uncertain. A mount or configuration failure exits 1. If the mount is busy, close the remaining files and retry the normal unmount.

The default state directory is `$XDG_STATE_HOME/astra-mount` or `~/.local/state/astra-mount`. Override with `--state-dir DIR` or `ASTRA_MOUNT_STATE_DIR`. Keep it private, durable and separate from the mountpoint. Each writable journal is bound to the gateway origin, branch and credential. Only one running process may hold it.

After an interrupted session, preserve this directory. If a disconnected mount remains, unmount it normally first. Rerun the same command with the same origin, branch, token and state. A different credential or a changed tunnel port selects a different journal. Before retiring an agent or rotating its token, confirm publication and retain a backup of pending work. Never erase a journal to clear an error.

## Recovering small edits

The shared drive journal stores changed byte ranges and the original commit, path and content ID for an existing file. A local sync writes those ranges and their metadata in one SQLite transaction. A crash before that transaction commits can lose buffered Linux writes. A failed write or local barrier must be retried before the process exits.

During publication the gateway can reconstruct a changed chunk from a bounded patch. A fragmented edit, a different base, or an oversized patch can require a full upload. A successful local sync alone gives no assurance that another computer can see the edit. Confirm the published branch before moving work to another machine.

A journal version number distinguishes the local bytes being published from later writes. It cannot identify a file across hosts. To resolve an uncertain save, the client traces first parents back to the attempted base in pages of up to 64 commits and checks the candidate commit against the recorded upload or patch evidence. The 32-step limit applies only to the continuity check.

An older full-page journal upgrades on mutation. Keep a complete copy of its state directory before changing versions. Older clients cannot interpret pending sparse edits.

Run `python3 -IB mac/Local/test_restart.py` to interrupt a packaged client and reopen it after a gateway restart. Run `python3 -IB mac/Drive/test_filesystem.py` for legacy journal handling, partial pages, an interrupted range update, conflicts and truncation.

## Test on one host

`python3 -IB tests/test_astra_live.py` tests write combining, injected failures and abrupt process exits against temporary SQLite journals. `python3 -IB tests/test_astra_mount.py` runs the adapter over a disposable loopback gateway. [Peer identity tests](../tests/test_linux_peer_identity.py) exercise clean and buffered handles across identical recreation without a kernel mount. For real FUSE mounts with a built native Linux executable, use this command as a regular account.

```sh
DRIFT_BIN="$PWD/drift" DRIFT_TEST_FUSE=1 python3 -IB tests/test_astra_mount.py
```

The kernel tests compare a fixed commit with a moving read-only branch, exchange a file with an independent sync client, enforce the write grant, verify a final save after unmount and check a viewer's late seek. Two 17-byte reads crossing the 8 MiB boundary of a 9 MiB fixture must produce one HTTP range response carrying 262,144 verified payload bytes in total. That measures gateway responses. Storage reads and protocol overhead are separate.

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
