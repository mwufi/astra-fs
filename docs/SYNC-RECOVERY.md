# Recover a working folder after an interrupted upload

Use this guide for **Work locally** in the full Mac app or [CLI folder sync](SYNC.md). The mounted Finder drive uses a separate journal. For drive recovery, see `docs/LIVE-MOUNT.md` in the full source checkout.

**Pause sync and close editors first.** After sync stops, back up the folder and its entire private state directory together, including hidden staging folders and SQLite companion files. Leave the originals in place. Never clear state, cancel uncertain uploads or use `--import-existing` to bypass recovery.

Each file publishes separately. Check each path with collaborators. If a peer deleted a file after your upload, retrying can remove the unchanged local copy. A newer local edit can **recreate that path on the branch**. Keep sync paused if either result would be wrong.

## Why recovery can stop

- **Missing receipt.** When the branch advances, sync checks for a saved upload result. The standard gateway expires idle uploads and receipts after 24 hours. A saved result can work even without history support.
- **Missing history.** For unresolved uploads, sync checks the latest 64 first-parent commits. The upload itself takes one slot, leaving room for 63 later commits. A custom gateway missing `GET /v1/log`, a history gap or a missing original revision can block recovery. Earlier files may already be confirmed. Ask the operator to check receipts and restore access to history and the original snapshots.
- **Restored or divergent branch.** The folder's private ledger keeps a trusted branch head. A local journal stamped with that same revision can finish while offline, restoring a displaced filename before the next remote request. Sync proves that each new remote head descends from the trusted revision before adopting it or replacing local files from it. A rewind or divergence pauses with **Branch history** in the Mac app or a branch-history error in the CLI. A gap beyond 4096 first-parent commits also pauses because continuity cannot be proved within the bound. Restore the newer branch head, or compare the paused folder with a fresh working folder. Keep the original folder and its state.
- **Uncertain final upload.** Before sending the final commit request, sync durably marks the upload as attempted. If its receipt is absent from both the current branch history and gateway staging, sync pauses with the source and pending record intact. An interrupted block upload that never reached this step can resume. A restored gateway may lack all old staging receipts, so do not clear the pending record to force a retry.
- **Older sync state.** A bound ledger created before trusted branch heads were recorded cannot establish history continuity from matching file bytes. If it already tracks files or has a pending operation, the updated client pauses. A journal without a recorded source revision needs gateway access before cleanup even when the ledger has a trusted head. Preserve that copy and its state. Compare it with a fresh folder before moving reviewed edits.
- **Download limit.** Verification can read an entire multi-chunk file from its original revision, even after deletion. Sync hashes ranges of up to 8 MiB. The limit applies to the whole file. Raising it can download other deferred files too. Check space and transfer costs first.

## Mac desktop

1. Open **Manage folder sync** beside **Local folder**. Choose **Pause sync** if active. Closing the window can leave sync running. Preserve the matching directory under `~/.astra-fs/Offline`, including `Astra Offline` and its sibling `state`.
2. For **Sync paused**, check access, space and folder contents. Choose **Review settings…** if available, adjust **Download limit** if needed (default 32 MiB per file), then **Resume sync**. For **Branch history**, preserve the local folder and state; restore the newer head or compare against a new folder. After a manual pause, reopen the original writable folder in **All files** and choose **Work locally…**. If the remote folder moved or disappeared, confirm its location before continuing.
3. At **Review deletions**, check both counts and compare the folders. The displayed names are samples. Choose **Resume sync…** then **Apply and resume** only for intended removals.
4. A replacement gateway credential selects a separate copy. If your operator supplies one, use **Work locally…** with the new grant and keep the original paused. Never point CLI sync at the app’s folder or state.

## CLI

Stop continuous sync with Ctrl-C. Run from the matching agent kit or checkout with Python 3.10+ and SQLite. Use the original `ASTRA_URL`, private `ASTRA_TOKEN_FILE` and explicit `ASTRA_BRANCH`. Set `subtree` to the original workspace-relative directory. For branch-root sync, omit `-- "${subtree:?}"` from the listing and `--subtree "${subtree:?}"` from both sync commands.

Check the grant and pinned tree. If access expired, obtain a valid grant for the original scope. Stop if the selected remote directory is missing.

```sh
python3 -IB scripts/astra.py access
pin=$(python3 -IB scripts/astra.py head "${ASTRA_BRANCH:?}")
python3 -IB scripts/astra.py ls --ref "${pin:?}" -- "${subtree:?}"
```

Where supported, inspect more history. This does not extend automatic recovery.

```sh
python3 -IB scripts/astra.py log "${pin:?}" --limit 100
```

For a whole-file comparison, set `revision` to a known commit ID, `remote_path` to the full workspace-relative file path and `comparison` to a new private filename outside all sync folders.

```sh
python3 -IB scripts/astra.py get --ref "${revision:?}" -o "${comparison:?}" -- "${remote_path:?}"
```

**Retry only after review.** Set `work` to the original CLI folder and `limit` to the approved per-file byte count. Use the original private state directory for `state`. Check your prior `--state-dir` or `ASTRA_SYNC_STATE_DIR` setting. The default is `$XDG_STATE_HOME/astra-sync` or `~/.local/state/astra-sync`. A single pass can publish changes and apply deletions without prompting.

```sh
python3 -IB scripts/astra_sync.py "${work:?}" --branch "${ASTRA_BRANCH:?}" \
    --subtree "${subtree:?}" --state-dir "${state:?}" --max-file-bytes "${limit:?}" --once
```

## If proof is still unavailable

Keep the original paused and intact. Confirm the remote directory still exists. For a separate CLI copy, choose two unused, non-overlapping paths `fresh` and `fresh_state` outside existing sync folders and state directories.

```sh
python3 -IB scripts/astra_sync.py "${fresh:?}" --branch "${ASTRA_BRANCH:?}" \
    --subtree "${subtree:?}" --state-dir "${fresh_state:?}" --max-file-bytes "${limit:?}" --once
```

In either client, compare the fresh copy with the backup. Check for deferred files before choosing unused names for reviewed edits. Copy only those edits. Leave peer deletions and replacements intact. On the CLI, repeat the fresh-folder command to publish. Check conflict copies, deferred files and branch contents before retiring any backup.
