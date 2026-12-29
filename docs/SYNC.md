# Sync an agent's working folder

`scripts/astra_sync.py` keeps ordinary local files and directories in sync with a writable Astra branch. **Deleting a previously synced file on either machine propagates that deletion.** Use a dedicated working folder, a scoped agent token and an independent backup. Keep the client scripts, credentials and sync state outside the folder.

## Connect a folder

Use Python 3.10+ with its standard SQLite module on Linux or macOS. Keep `astra_sync.py` and `astra.py` together in a trusted directory. Run from the root of the agent kit or checkout. This example assumes the operator created branch `render-42` and granted this agent writes under `videos`.

```sh
export ASTRA_URL=https://astra.internal.example:8443
export ASTRA_TOKEN_FILE=/run/secrets/render-42.token
export ASTRA_BRANCH=render-42
python3 -IB scripts/astra.py access

work="$HOME/Astra renders"
python3 -IB scripts/astra_sync.py "$work" --subtree videos --once
```

The first run creates the final directory if absent. Its parent must exist. Use a local filesystem supporting hard links, directory locks and durable renames. The folder must belong to the agent and prohibit group and other writes. Keep the token in a private file owned by that account, mode 0400 or 0600. Every gateway token can read the entire workspace. The subtree constrains which paths this client syncs and must fit the write grant.

Use `--branch NAME` to override `ASTRA_BRANCH` (default `main`). Omit `--subtree` only for a token with write access to the branch root. The selected remote directory maps directly to the local folder. For example, `"$work"/shot.mp4` maps to `videos/shot.mp4`. An empty folder can bind before the remote directory exists. A parent outside the grant must already exist.

For an existing nonempty directory, inspect every file first. Add `--import-existing` on the first invocation to merge it with the branch. This authorizes publishing eligible local files immediately. Files missing on one side at first import are copied to it. A later mismatch in folder identity, gateway, branch or subtree stops the client. To change targets, start with a separate new work folder.

## Work online or offline

Run one pass at job boundaries with `--once`. For ongoing sync, leave the following command running in the foreground.

```sh
python3 -IB scripts/astra_sync.py "$work" --subtree videos --interval 5
```

Use closed-file handoffs or pause sync while making in-place changes to an existing file. A program can hold an open descriptor to the old inode after an atomic replacement. Writes through that descriptor may disappear on close. An editor that saves a temporary file and renames it into place avoids that particular hazard.

The command-line client polls every five seconds by default and retries transient connection failures. Local files stay usable offline. Stop with Ctrl-C and rerun with the same folder, configuration and token. To avoid publishing an unfinished render, finish and close it outside the folder on the same filesystem, then move it in.

Each completed pass prints one JSON line with the branch and commit, operation counts, conflict paths and skipped paths. Progress and failures go to stderr. Exit 0 means a completed pass, which can include conflicts or deferred files. Exit 3 means repeated concurrent changes prevented convergence. Exit 1 indicates another error. Check the reported cause, then rerun. Counts describe the final comparison, and a retry can reconcile an earlier successful operation without counting it again.

## Limit local storage

Add a per-file download limit **from the first run** and keep it on subsequent runs. This example defers remote files larger than 128 MiB.

```sh
python3 -IB scripts/astra_sync.py "$work" --subtree videos --once \
    --max-file-bytes 134217728
```

A deferred remote file appears in `skipped`. A pending local change at the same path also appears in `deferred_conflicts`. The client can follow a peer rename above the limit by reusing a verified local source. The client leaves its path absent or preserves an existing local version. It creates no placeholder and never treats an unseen file as deleted. Raise or remove the limit to reconcile it. The limit applies to incoming files individually. It does not cap total disk usage, evict existing files, prevent uploads or turn a deletion of a previously synced file into a local eviction. Each downloaded file needs room to stage a complete replacement. For a specific byte range, use `astra.py get` with `--offset` and `--length` outside the sync folder. Use the Mac player's timestamp seek for a movie segment.

## What happens when two agents edit

- The client compares a local SHA-256 and the gateway's immutable file `content_id` with their last common versions. Unchanged local device, inode, size and nanosecond timestamps allow reuse of the previous hash. Reads pin a commit and verify the exact byte ranges. Writes require an exact branch head. A stale head triggers a fresh comparison.
- If both agents write different bytes at the same path, the branch version keeps the original name. The client saves its local version beside it, for example `shot (conflict 19d30280cc3c).mp4`, and publishes that copy too. Review both versions before removing either. Equal edits converge without another upload. An edit wins over a simultaneous deletion of the previous bytes.
- Unchanged file moves with a matching inode and digest use a metadata rename. The receiving client can reuse its previous local bytes. A moved folder can involve multiple file renames and empty-directory operations. Only tracked empty directories are removed. A file-versus-directory conflict stops the pass so you can move one version aside.
- Each upload is a separate commit. Ordered metadata batches contain at most 256 operations. Other clients can see intermediate commits. Use a separate branch when reviewers need to approve a complete set of changes.

## Safety and recovery

Sync covers regular-file contents, paths and empty folders. It does not mirror ownership, modes, timestamps, extended attributes or links. New local files are private. Visible symlinks, hard-linked files, special files, foreign owners, nested devices and ambiguous case or Unicode names stop the pass. Use physical directory paths without symlink components.

Clean replacements keep the local owner's read and write restrictions. A unique content match during a remote move can carry local Finder tags and comments on macOS, or `user.xdg.tags` and `user.xdg.comment` on Linux. Other attributes, executable bits and ACLs are outside this behavior. Tags on a conflicting edit stay with its local conflict copy. A macOS resource fork blocks destructive replacement or deletion. Quarantine also blocks replacement. Preserve a complete independent copy of such files before resolving the issue. No attributes are sent to another machine.

The client skips dot names including `.git`, `.gitignore`, `.gitattributes`, `.github`, `.env`, `.DS_Store` and `.astra-previews`. It also skips common key, credential, token, editor backup and Finder metadata names. Files ending in `.key` are skipped, including Keynote files. These excluded files are absent from the sync result's `skipped` count. The client does not read `.gitignore`, so visible build output, caches and regular files in `node_modules` can upload. If a selected `node_modules` tree contains excluded entries, the pass now stops rather than claiming a partial dependency tree is synced. A visible symlink or hard-linked file also stops the pass. Use an archive or a separate workflow for those trees.

If a tracked file is renamed into an excluded name while continuous sync is active, its previous shared path can be deleted while the new path stays local. Pause sync before such a rename and inspect both copies. The client rejects recognizable Astra bearer tokens and private-key headers in scanned data. These safeguards cannot identify every secret. Review the folder before binding and never put secrets in it.

A private SQLite database records the folder binding, last common versions and interrupted operations. By default it lives under `$XDG_STATE_HOME/astra-sync` or `~/.local/state/astra-sync`. Override with `--state-dir DIR` or `ASTRA_SYNC_STATE_DIR`. Use a durable, owner-only directory outside the working tree. Preserve it across restarts. Only one sync process may hold a given work folder.

The ledger also pins the latest accepted branch commit. A local journal bound to that exact commit can finish safely while offline. Before comparing files or applying a new remote version, the client proves that the remote head follows the trusted commit through first-parent history. A rewind, divergent history or an unprovable gap of more than 4096 commits pauses sync. The same check applies after a restart. A final upload attempt with no provable receipt stays pending for review. An older bound ledger that already tracks files but has no trusted head pauses on upgrade; file hashes alone cannot prove branch ancestry. [Preserve and review that folder](SYNC-RECOVERY.md) or start a new one.

The local ledger records the incoming content identity before a replacement becomes visible. Recovery can complete an interrupted install when the current branch descends from the accepted revision. A missing name while a conflict sibling is being linked cannot be treated as an ordinary deletion. The client retains unfamiliar displaced bytes for manual recovery.

Before removing or replacing a clean local file, the client reads the displaced bytes and compares their digest to the last shared version. This catches editors that restore the previous timestamp after writing different bytes of the same length. A change before installation can be restored and compared again. A change detected after installation keeps the old file for inspection. After a new download the next scan hashes the installed file once before caching its full local stamp. These checks add local disk reads and can briefly leave a name absent during replacement. They add no file downloads.

If an older client stopped after installing a replacement and left an unverified `old` file behind, the new client may request manual recovery. Preserve both files as described below. An abrupt process exit test covers the journal handoff. Power loss and edits through an already unlinked handle remain separate risks.

If an upload was interrupted, [check what reached the branch](SYNC-RECOVERY.md) before retrying. Each file publishes separately. An unfinished transfer can resume from the last acknowledged offset while the gateway retains the staged bytes and the token and upload inputs remain unchanged.

Downloads restart from the pinned source on a fresh comparison. Leave private `.astra-sync-*` folders in place so the client can recover interrupted replacements and removals. If the client reports a retained `old` file, stop other writers and preserve that file and the current visible version before manual recovery. Never clear the database to resolve a conflict.

The gateway supplies the full metadata tree for a comparison. Very large namespaces are subject to the gateway's response limit. In the source checkout, run `python3 -IB tests/test_astra_sync.py` against a disposable loopback gateway. Set `DRIFT_BIN` to exercise the native Linux reader and writer.
