# Portable layer export

Build the standalone Blood package in `labs/layer_sync`.

```sh
blood check
blood test --release --engine native
blood build --release -o astra-pack
python3 -IB test_pack.py ./astra-pack
```

## CLI

```sh
astra-pack fingerprint ROOT
astra-pack ROOT START END PARENTHEX SEQ > candidate.apack
```

* `fingerprint` prints 64 lowercase hex digits and LF. It needs only `ROOT/base` from the layer. Every entry must be a regular file named by its canonical decimal ID from 1 through 1,000,000. Include empty and untouched files.
* Export reads `ROOT/layer.wal`. START and END are absolute decimal byte positions covering one or more complete synced batches. START is inclusive, initially 40 for `ALOG/02\n` or 8 for legacy `ALOG/01\n`. END is exclusive. Use a boundary observed after successful SYNC. The caller must retain its own acknowledged cursor. A valid seal alone cannot prove receipt of an acknowledgement.
* SEQ is a positive decimal u64. Supply 64 zeroes for PARENTHEX exactly when SEQ is 1. Otherwise supply the previous portable object's full lowercase SHA-256 hex. The local cursor and portable sequence are independent. One export can cover several local batches.
* Exit 0 returns only the binary object on stdout. Invalid inputs fail before output. Discard output after any failure, including a broken pipe.

The exporter pins the root and base directories. It snapshots the regular, singly linked WAL under the layer's shared file lock. It validates every batch in that snapshot, including batches outside the requested range. Checks cover absolute positions, sizes, counts, previous seals, SHA-256, exact record boundaries and each local file's length, device, inode, change time and write bounds. It rejects truncated batches. Version 2 also pins the final seal in bytes 8 through 39, detecting loss of a complete suffix even when exporting an earlier prefix. A later successful append does not alter the selected range. Base files must remain immutable. Their identities are checked before and after hashing.

## Reusing a base fingerprint

By default every invocation hashes all base bytes. To opt in, provision a dedicated private directory on the same local filesystem as the immutable base. Use one directory per layer.

```sh
mkdir -m 700 DIR
astra-pack --cache DIR fingerprint ROOT
astra-pack --cache DIR ROOT START END PARENTHEX SEQ > candidate.apack
```

Choose this path and its ancestors as trusted operator state outside the layer. Never let a client supply the path or its contents. Reuse depends on stable device and inode numbers and reliable change times. Leave the option off for mutable or untrusted storage, clocks that can roll back, metadata replay, or when checking for silent data corruption. A checksum detects accidental cache damage. A process with the same account can forge it.

* Every call inventories all numeric IDs. The local key covers the root identity and the base directory and each file's device, inode, length, mode, link count, change time and modification time. Before stdout the exporter checks every file again, verifies the base directory and reopens the requested root to confirm its identity. Export still verifies the entire WAL.
* A missing, mismatched, truncated or corrupt record triggers full hashing. Before hashing, the exporter creates an exclusive temporary file and checks its filesystem timestamp. If any source change time is as new or newer, it skips saving this result to avoid same-tick reuse. Otherwise it rechecks the inventory, syncs the file, atomically renames it and syncs the directory.
* The single 104-byte `apack-base-v1` record contains `AFCAC01\n`, the inventory key, the base fingerprint and SHA-256 of the preceding 72 bytes. The directory and record must belong to the effective user with modes 0700 and 0600 respectively. Linked records, unsafe paths and I/O errors fail the call. A cache hit still costs two metadata scans and sorting, which may dominate for many tiny base files.

## Encoding

All integers are little-endian. Digests in the object are 32 raw bytes. The base fingerprint is SHA-256 of `ABASE01\n` followed, in ascending **numeric** ID order, by each u32 ID, u64 length and SHA-256 of the complete base file. There are no names or local filesystem identifiers in this input.

| Offset | Field |
| ---: | --- |
| 0 | Eight bytes `APACK01\n` |
| 8 | Base fingerprint |
| 40 | Parent object digest |
| 72 | u64 sequence |
| 80 | u64 number of writes |
| 88 | Each write in original order, u32 ID, u32 length, u64 offset, then exactly length payload bytes |

Overlapping and repeated writes keep their order. The local WAL and the object each have a 128 MiB ceiling, with at most 65,536 writes of 1 through 4,194,304 bytes each. The exporter buffers the bounded WAL snapshot and selected object. Base hashing uses a reusable 1 MiB window and one file at a time.

The caller hashes **all** stdout bytes, stores the immutable object at `layers/<lowercase digest>` and conditionally advances `refs/layer` to the 32-byte digest. The exporter has no remote state. The publisher and receiver must check the actual predecessor, consecutive sequence, fingerprint and all ranges before application, reject stale advances and recognize an exact retry. A local WAL seal is host-specific and cannot serve as a portable parent.

## Verification and cost

To include the session test, use a checkout containing the pinned layer and driver or extract them alongside a copy of this package in a disposable directory. Session tests cover `5304ae6:labs/layer` and legacy `385994e:labs/layer` with `ec4941d:scripts/layer_client.py`. Pass the layer executable as the second argument.

```sh
python3 -IB test_pack.py ./astra-pack ../layer/astra-layer --benchmark 11
```

Two independently created roots produced different local WALs and identical portable bytes for the same edits. The suite checks exact bytes against a Python oracle, overlapping writes, unsynced isolation, shared locking, identity replacement, damaged seals, re-sealed invalid metadata and numeric limits. It also changes a file while restoring its mtime, replaces the root, base and WAL during export, mutates files with a layer session open, and tests cache damage and links. An additional legacy v1 boundary run filled a 128 MiB WAL with one batch of 32 writes to a 4 MiB file. The exporter returned 134,216,688 bytes with the expected SHA-256 on both hosts.

Each of 11 repetitions launches three fresh processes, first without caching, then with an empty cache, then with the resulting durable record. Medians are **wall / child CPU in ms** through stdout capture and exit, including sync on fill. The fixture uses one generated 64 MiB file, v2 WAL batches, distinct random 128 KiB regions and Blood 0.0.25 release builds. OS caches were uncontrolled. Oracle checks, fixture generation, transport and remote publication are excluded.

| Host | Operation | Full hash | Durable fill | Hit |
| --- | --- | ---: | ---: | ---: |
| macOS ARM | Fingerprint | 35.30 / 32.80 | 43.80 / 33.05 | 4.27 / 1.79 |
| macOS ARM | 1 × 4 KiB | 37.95 / 33.72 | 46.37 / 33.73 | 5.19 / 2.09 |
| macOS ARM | 128 × 4 KiB | 37.12 / 33.81 | 52.42 / 34.79 | 5.72 / 2.55 |
| macOS ARM | 128 × 16 KiB | 40.77 / 35.19 | 55.83 / 35.88 | 9.25 / 3.84 |
| Linux VM | Fingerprint | 40.39 / 40.19 | 42.06 / 40.60 | 1.18 / 0.88 |
| Linux VM | 1 × 4 KiB | 41.67 / 41.34 | 44.41 / 42.93 | 1.36 / 1.01 |
| Linux VM | 128 × 4 KiB | 41.57 / 41.04 | 42.93 / 41.41 | 2.41 / 1.95 |
| Linux VM | 128 × 16 KiB | 46.24 / 45.00 | 50.10 / 45.99 | 7.72 / 6.40 |

For 128 × 4 KiB, all modes read and validate a 530,568-byte WAL and return the same 526,424 bytes. At 16 KiB the corresponding sizes are 2,103,432 and 2,099,288 bytes. A hit avoids reading 67,108,864 base bytes. Filling the cache increased the cost of a one-off export on both systems. Reuse recovered that cost on the second export in these measurements.
