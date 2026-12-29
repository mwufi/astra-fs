# Verify one restored folder with Blood

Use `drift verify-folder REV PATH DIR` on Linux or [Apple Silicon macOS](BLOOD-MAC.md) to compare an existing local directory with one folder in an Astra snapshot. The command reads every selected file on both sides. It checks the origin directly, even when `DRIFT_CACHE` or `--cache` is set. It writes no files, objects or branch references. Ordinary reads can update filesystem access times.

After a [folder import](NODE-MODULES.md), use the returned commit ID to check either the original directory or a fresh restore. A branch name also works. Astra resolves it once and reports the pinned ID. For a workspace configured through `DRIFT_STORE`, the following commands check a restored `node_modules` folder.

```sh
pin=$(./drift head main)
./drift --stats verify-folder "$pin" Projects/demo/node_modules ./restored/node_modules
```

`PATH` is a nonempty workspace-relative folder path. `DIR` names the corresponding local directory itself. Use a path with no symlink components. On macOS, `/tmp` and `/var` are usually symlinks, so use the physical paths under `/private/tmp` and `/private/var`. Keep writers paused until the command exits. A successful check exits zero and prints one JSON object. A failed check exits nonzero. Keep the source and investigate any mismatch before relying on a restore.

| Result field | Meaning |
| --- | --- |
| `verified`, `path` | Pinned commit ID and selected workspace path |
| `files`, `directories`, `links` | Counts in the selected tree, including the root directory and empty entries |
| `bytes` | Sum of regular file lengths, counting each name |
| `pack_bytes`, `pack_reads` | Storage bytes and reads for the union of selected pack spans, excluding metadata |

`--stats` separately reports total storage operations on stderr, including the branch lookup when applicable, commit and selected metadata pages. It excludes reads of the local directory. For a private S3-compatible origin, use the existing [native store configuration](TEST-LAB.md#a-real-bucket-and-two-clients) with a read-only credential and a trusted bridge.

## What the check proves

- Local names, kinds, regular file lengths and bytes, regular file and directory permission bits and raw symlink targets must match. The walk rejects extra or missing entries, special files, cross-device descendants and unsafe links. A case-only rename is a mismatch even on a case-insensitive volume.
- The verifier opens one name at a time relative to a pinned directory descriptor, applying no-follow flags to every component. It uses descriptor-relative metadata and link reads. Deep names can exceed the platform’s single-call pathname limit. This walk works without procfs.
- The selected root defines the boundary for links. A package link such as `.bin/tool → ../tool/run.js` stays inside the selected folder. A link out of that folder fails verification even if the target remains in the wider workspace. The command never follows a stored link.
- Local identity and metadata are checked again after remote reads to detect concurrent changes. This detects common races, including a replaced file whose length and modification time were preserved. A live directory can change after a check. Use a quiet directory or filesystem snapshot for a stable comparison.
- The verifier reads the required metadata pages, groups selected extents by pack, and merges touching, repeated and overlapping spans. It checks chunk and frame digests. A fully covered pack also receives whole-pack digest verification. A partial read makes no claim about bytes outside the requested spans. Use `drift verify REV --history` for whole-history verification.
- Modification times across machines, symlink permissions, hard-link identity, ownership, ACLs, extended attributes and sparse allocation are outside the comparison. A preview seeking a segment of a large movie should use `drift cat` with `--offset` and `--length`. Folder verification reads every selected byte.

## Reproduce on Linux or macOS

Build from a trusted checkout with Blood 0.0.25 and use a Python environment with the [lab dependencies](TEST-LAB.md). The optional Moto test uses generated data, a loopback S3 endpoint and synthetic credentials.

```sh
blood check
blood test --release --engine native
blood build --release -o drift
DRIFT_BIN="$PWD/drift" DRIFT_TEST_MOTO=1 python3 -IB tests/test_verify_folder.py
```

The [tests](../tests/test_verify_folder.py) cover a nested directory path exceeding 1,024 bytes, multiple directory-read buffers, a case-only rename and a symlink substituted for an ancestor. The wire test places two adjacent chunks, a duplicate and a separate framed extent inside a 2,228,246-byte pack. The selected tree contains 131,095 logical bytes. The emulator observed two exact HTTP 206 reads totaling **131,090 bytes** and zero writes during verification. The omitted gap and unrelated metadata pages stayed unread. The test also changes a local file during the remote transfer and confirms that verification fails.

On a shared x86-64 Boat guest, the [synthetic package fixture](../tests/folder_benchmark.py) generated 10,000 files, 203 directories and 200 links. Three fresh verifier processes checked the same restored tree per backend. Each read 40,960,000 pack bytes in 10 requests with 52 total storage reads, zero writes and zero Astra cache hits. Median wall time was 0.207 s for local storage and 0.650 s for Moto 5.2.7 on loopback. These measurements include process startup, leave the kernel page cache alone and exclude public-network latency.
