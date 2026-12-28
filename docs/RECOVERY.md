# Recover a writable Astra FS mount

A writable mount pins a commit, writes into a new private spool and publishes once on clean unmount. A successful file `fsync`, `fdatasync` or directory `fsync` checkpoints the current names, modes, modification times and all linked local files in that spool. The branch head stays pinned at the store until a writer publishes. Other writers can advance it independently.

For an editor that saves by renaming a temporary file, sync the file, rename it, then sync the containing directory. A crash between those syncs can leave the file under its temporary name. Closing a file alone gives no durability guarantee. Concurrent applications must coordinate when they need a consistent snapshot across multiple writes.

Choose a private local filesystem that supports file and directory fsync, flock and atomic rename. The spool must be outside the mount, store and cache. Keep its parent on storage that outlives the process. A stopped disposable VM can lose its entire disk. Preserve the **whole spool**, including `checks-v1/`, before stopping the guest.

## After a crash or a failed unmount

1. Stop all access to the mount. If a killed mount still appears in `findmnt`, detach that specific mount with `fusermount3 -uz "$mnt"`. Do not unmount unrelated paths.
2. Retain the spool untouched. If a publish response was lost, inspect `./drift head main` and `./drift log main` for the candidate ID first. An accepted publication can outlive its response.
3. Use the same store, set `spool` to the original directory, and choose a new branch. This procedure leaves the original branch and the recovery files intact.

```sh
set -eu
test -f "$spool/pending.json"
base=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base"])' "$spool/pending.json")
rescue="rescue-$(date +%s)"
./drift fork "$base" "$rescue"
python3 bridges/mount.py --bin ./drift --store "$DRIFT_STORE" recover "$spool" "$rescue"
./drift verify "$rescue"
./drift diff "$base" "$rescue"
```

Inspect the restored work before merging or removing any files. A conflicting writer causes exit 3 and leaves the latest checkpoint available. Recovery also requires the original base and its immutable objects. With no `pending.json` there is no committed local checkpoint to recover. Temporary files and inode numbers alone do not establish the namespace.

## Durability and limits

The overlay flushes each changed inode and creates a checksum marker under `checks-v1/`. Its filename is the SHA-256 of the exact manifest bytes followed by fixed-length binary SHA-256 digests of local files in inode filename order. It syncs the marker, its directory, the staging manifest and the spool directory before replacing `pending.json`, then syncs the spool directory again. The manifest keeps the original v1 `base`, `entries` and `dirty` fields.

The first write after a checkpoint copies the affected file into another private inode. Truncation copies only the retained prefix. Checkpoints reuse unchanged inodes. Old generations stay protected until replacement is durable, including when the final directory sync reports an error. A crash during a sync may expose either complete checkpoint. After an I/O error, stop editing, preserve the spool, and inspect recovery before resuming.

The mount and recovery commands hold an exclusive advisory lock on the spool directory. Recovery checks the manifest and inode bytes against the marker before invoking the native seal. Legacy spools lack the checksum directory and cannot detect same-length damage. Direct `drift seal` is a low-level command for trusted, offline input and bypasses the adapter's lock and checksum check. The checksum detects accidental damage. Anyone with write access to the spool can change both content and markers.

Each checkpoint traverses the namespace. Metadata must fit in memory and `pending.json` is limited to 512 MiB. Reserve space for the last checkpoint and another copy of each file edited since that checkpoint. Changes after the last successful sync can be lost. A local checkpoint provides no replication, remote durability, or transaction isolation between writers.

## Kernel behavior and tests

The adapter defaults to FUSE 3. It supports same-mount replacement, Linux `RENAME_NOREPLACE` and `RENAME_EXCHANGE`, independent open handles, append, truncation and relative symlinks within the v1 format. It rejects whiteouts, invalid UTF-8 names, absolute symlink targets and targets with `..` components. File data stays readable and writable through open handles after unlink or replacement. To keep libfuse temporary names out of checkpoints, the mount uses `hard_remove`. Some kernels return `ESTALE` on metadata operations such as `fstat` or `fchmod` after unlink. Apply mode or timestamp changes before detaching the name.

Run the first command without a kernel mount. The remaining checks require an unprivileged Linux FUSE 3 guest, a built CLI, Git, sed and Python with SQLite and mfusepy.

```sh
python3 -m unittest discover -s tests -p test_journal.py
python3 tests/live_recovery.py ./drift
python3 tests/live_posix.py ./drift
```

The crash test kills only its own mount process, verifies an active spool cannot be recovered, and rejects same-size corruption before restoring the acknowledged checkpoint to a fresh branch. The editing test runs a local generated Git project and SQLite commits in rollback and WAL modes, then checks both after a cold checkout. These tests exercise one kernel mount and one client at a time.
