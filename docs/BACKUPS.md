# Back up every branch and restore offline

Use [astra_backup.py](../scripts/astra_backup.py) as a trusted storage operator. It captures the current branch names, their exact commit IDs, and every commit, page and pack reachable through either parent of those commits. The result is a private local directory. A restore creates a separate local DriftFS v1 store. Neither operation changes the source store. For a single branch or an incremental fast-forward mirror, see [drift mirror](WORKFLOWS.md#retain-and-audit-history).

## Choose a recovery point

Pause all publishers, including maintenance jobs, for the duration of the backup if you need a consistent point in time. Keep the source available for reads. Save independent records of the expected heads and the time of the backup. Inspect the branch list before capture. A deleted branch cannot be discovered from its former name. Older versions reachable from a surviving branch are included, even through a merge's second parent.

Use a local POSIX filesystem on macOS or Linux that supports exclusive directory rename and directory sync. Choose a trusted parent directory on an encrypted volume with enough room for the reachable objects and temporary bookkeeping. Backups and restored stores must each have a **new, unused name**. The tool refuses to replace even an empty directory.

For an S3-compatible source, use Python 3.10+ with SQLite and the gateway's boto3 installation. Use a dedicated read-only storage identity. It needs list permission on the refs prefix and read access to refs, commits, pages and packs. Provide any required decryption access through your storage provider. Configure credentials, region and endpoint through the same trusted SDK mechanism as the gateway. Keep credentials out of command arguments. Use only a private bucket or prefix that you administer.

## Create the backup

Run from a trusted source checkout in a Bash shell. The example assumes that `vault` already exists. Replace both locations with your own. Use an absolute local object-store directory in place of the S3 URI for a directory-backed gateway.

```sh
set -eu
umask 077
vault=/mnt/private-backups
store=s3://your-private-bucket/astra-workspace
backup="$vault/astra-$(date -u +%Y%m%dT%H%M%SZ)"
report=$(python3 -I -B scripts/astra_backup.py create --store "$store" "$backup")
printf '%s\n' "$report"
anchor=$(printf '%s' "$report" | python3 -c 'import json,sys; print(json.load(sys.stdin)["manifest_sha256"])')
```

The report includes branch and object counts, total unique immutable object bytes, the manifest digest and whether the optional native audit ran. **Save the digest separately** in a protected record together with the recovery point. A later verification against this trusted digest detects a substituted manifest, including a valid older set of branch heads. The digest is unsigned. It cannot establish which version was current before capture. Identical head maps produce the same digest.

The backup contains `manifest.json` and `store/`. Protect both. The manifest lists private branch names and commit IDs. The store contains actual historical contents, including all bytes of each reachable pack. A pack can contain additional data from files no longer named in the backed-up snapshots. Credentials, gateway configuration, caches, SQLite staging, pending uploads, upload receipts from the service database and unrelated bucket objects are excluded. Any secret previously published as workspace data remains part of those historical bytes.

## Rehearse a restore without the source

Disconnect the source or run on an isolated recovery host with the trusted source checkout, backup and independently retained digest. The following commands reuse `backup` and `anchor` from the example. Choose a new destination for every drill.

```sh
recovery="$vault/drill-$(date -u +%Y%m%dT%H%M%SZ)"
python3 -I -B scripts/astra_backup.py verify "$backup" --expect "$anchor"
python3 -I -B scripts/astra_backup.py restore "$backup" "$recovery" --expect "$anchor"
```

On Linux, append `--bin ./drift` to any of these three commands for an independent audit with the trusted Blood binary. It receives only a local path and a minimal environment. It must agree on every head and reachable count, with zero unreferenced canonical objects. Without this switch the reference codec verifies all reachable data directly. Both verification and restore work with no AWS credentials, SDK or network.

The restored directory itself is the object store. Point a separate gateway at it with `--store "$recovery"`, a new private state directory, and current [access policies](GATEWAY-AUTH.md). Omit `--init`. Keep the original recovery copy offline. Compare each branch and test representative pinned range reads before allowing writes. Record the elapsed restore time and the last usable recovery point.

If this restored store is later used at an existing gateway address, its branch heads may be older than a Mac or agent working folder. Preserve those folders and their private sync state. Current sync clients pause when a trusted local branch head is missing from the restored branch's first-parent history. A backup manifest proves the captured bytes, not that a restored branch is fresh enough for an already synced client.

This is a logical backup of published history. It excludes detached snapshots, abandoned proposals, in-progress uploads, prior S3 versions of overwritten keys and unreferenced packs. Create an explicit retention branch for a detached commit before freezing writes if it must survive. Keep multiple generations so a branch deletion cannot remove your only recovery point. For full service recovery, including staged transfers, retain a separate quiesced state snapshot and follow the [operations guide](GATEWAY-OPS.md#back-up-and-restore). A new storage location requires new gateway state. Clients must restart unfinished uploads from their original files.

## Verification and failure handling

- Capture lists branches and pins their heads before copying. It repeats both checks before publication. A changed name or commit aborts the run. A scan cannot exclude a transient change that reverted between reads or a write after the final observation. Use a write fence for a consistent cut.
- A private SQLite work list tracks visited objects and pending parents on disk. Shared immutables are requested once from the source during capture. Each new local copy is read back and hashed. The existing snapshot verifier checks paths, metadata, pack lengths, chunk spans and frames. Repeated history can require repeated **local** reads of the same pack.
- Memory depends on one snapshot's metadata and a bounded number of object buffers. A whole logical file is never assembled for transport. The reader limits branch count to 100,000 and combined uncompressed page bytes per snapshot to 128 MiB. Standard v1 page and pack limits still apply. Python objects, decompression and the optional native audit require additional memory.
- A same-filesystem, exclusive rename publishes the completed directory only after verification. Exit 3 means a branch conflict or a name collision on the target filesystem. Check the branch set and use a case-sensitive volume for names differing only by case. Other errors are nonzero. If the parent-directory sync fails after rename, inspect the published directory and repeat into a new target before relying on it. An abrupt process death can leave a private `.astra-backup-*` scratch directory. Preserve it for inspection and never treat it as a completed backup.

## Reproduce the recovery drill

```sh
python3 -B tests/test_astra_backup.py
# With the Linux binary and the isolated Moto test dependencies
DRIFT_BIN="$PWD/drift" ASTRA_BACKUP_MOTO=1 python3 -B tests/test_astra_backup.py
```

The [tests](../tests/test_astra_backup.py) cover both-parent history, deleted branch names, independent heads, mutations during capture, corruption of old data, malformed frame metadata, substituted manifests, concurrent destination creation and a newly credentialed gateway. The optional case reuses the [loopback emulator](GATEWAY-S3.md), records only GET operations during backup and stops the emulator before verification and restore. A viewer then reads 4 KiB near the end of a 48 MiB file on the recovered gateway. This exercise does not validate a particular cloud account or provider's durability.
