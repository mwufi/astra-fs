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

* `fingerprint` prints 64 lowercase hex digits and LF. It reads only `ROOT/base`. Every entry must be a regular file named by its canonical decimal ID from 1 through 1,000,000. Include empty and untouched files.
* Export reads `ROOT/layer.wal`. START and END are absolute decimal byte positions covering one or more complete synced batches. START is inclusive, initially 40 for `ALOG/02\n` or 8 for legacy `ALOG/01\n`. END is exclusive. Use a boundary observed after successful SYNC. The caller must retain its own acknowledged cursor. A valid seal alone cannot prove receipt of an acknowledgement.
* SEQ is a positive decimal u64. Supply 64 zeroes for PARENTHEX exactly when SEQ is 1. Otherwise supply the previous portable object's full lowercase SHA-256 hex. The local cursor and portable sequence are independent. One export can cover several local batches.
* Exit 0 returns only the binary object on stdout. Invalid inputs fail before output. Discard output after any failure, including a broken pipe.

The exporter pins the root and base directories. It snapshots the regular, singly linked WAL under the layer's shared file lock. It validates every batch in that snapshot, including batches outside the requested range. Checks cover absolute positions, sizes, counts, previous seals, SHA-256, exact record boundaries and each local file's length, device, inode, change time and write bounds. It rejects truncated batches. Version 2 also pins the final seal in bytes 8 through 39, detecting loss of a complete suffix even when exporting an earlier prefix. A later successful append does not alter the selected range. Base files must remain immutable. Their identities are checked before and after hashing.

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

Two independently created roots produced different local WALs and identical portable bytes for the same edits. The suite checks exact bytes against a Python oracle, overlapping writes, unsynced isolation, shared locking, identity replacement, damaged seals, re-sealed invalid metadata and numeric limits. An additional boundary run filled a 128 MiB WAL with one batch of 32 writes to a 4 MiB file. The exporter returned 134,216,688 bytes with the same expected SHA-256 on both hosts.

Medians below cover process launch through stdout capture and exit, with a legacy v1 WAL, a generated 64 MiB base, Blood 0.0.25 release builds and uncontrolled OS caches. Times are wall / child CPU in milliseconds. The benchmark excludes fixture generation, validation by the oracle, transport and remote publication.

| Operation | WAL bytes | Output bytes | macOS ARM ms | Linux VM ms |
| --- | ---: | ---: | ---: | ---: |
| Fingerprint | — | 65 | 34.89 / 31.76 | 39.80 / 39.48 |
| 1 × 4 KiB | 4,248 | 4,200 | 34.58 / 31.70 | 41.12 / 40.74 |
| 128 × 4 KiB | 530,536 | 526,424 | 35.96 / 32.58 | 42.92 / 42.39 |
| 128 × 16 KiB | 2,103,400 | 2,099,288 | 37.83 / 33.74 | 48.91 / 47.27 |

The 128-write export removes 4,112 bytes of local framing and identity information. The dominant cost here is recomputing the full base fingerprint even for a single small edit. There is no cross-request fingerprint cache.
