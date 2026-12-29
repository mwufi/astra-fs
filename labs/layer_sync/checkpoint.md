# Local checkpoint experiment

A checkpoint gives a new reader a complete immutable base at a selected APACK01 head. It can start a separate chain at sequence one. Named history remains on its original base and packs. Nothing in ordinary sync, the wire formats or the live head changes.

## Build from one trusted base and chain

Use a private peer directory containing only `base/` with the old numeric files. Supply its trusted ABASE01 digest and matching file sizes. Use a fresh destination name under a private, stable, pre-existing parent outside the peer. All writers must cooperate with the native directory locks.

```python
from labs.layer_sync import checkpoint, safe_replay

head, _ = mirror.load()
receipt = safe_replay.receive(mirror, layer, exporter, peer, base, sizes, expected=head)
manifest = checkpoint.create(mirror, layer, exporter, peer, destination, base, sizes,
                             expected=receipt.digest)
trusted_digest = manifest.digest
verified = checkpoint.verify(exporter, destination, expected=trusted_digest)
```

If the peer is already replayed, use its trusted receipt and skip the first receive. Never reset an uncertain receipt. Make the completed directory read-only to consumers. To write again, copy its verified `base/` to a fresh private root and bind a separate empty mirror to `verified.new_base` and the same sizes. Keep the old base, namespace and receipt for old readers. An old pin still resolves and verifies through the original chain.

## What is verified

The directory holds `base/` and a **112-byte** file named `checkpoint`. The fixed little-endian layout `<8s32s32sQ32s` contains `ACKPT01\n`, old base fingerprint, source head digest, source sequence and new base fingerprint. Retain SHA-256 of the entire manifest through a trusted channel. An untrusted manifest alone cannot establish provenance. Offline verification checks that digest and recomputes the new fingerprint using the native exporter. It needs no historical object reads.

Creation verifies every parent, sequence, range and hash from the selected head to the old base. A shared root lock excludes native writers. The exporter flattens the complete ALOG/02 log into one logical batch for exact comparison with the verified edits. A fresh native read-only layer streams the resulting files in numeric ID order, including untouched and empty files. The fingerprint of those bytes must equal the native fingerprint read back from staging.

## Publication and recovery

The destination parent lock serializes cooperating builders. Files, manifest and directories are synced in a private sibling before a single rename, followed by parent sync. Only the final name is a checkpoint. An interrupted build can leave a private `.building-*` directory. This experiment never reuses or removes those directories. An exact retry revalidates the source and finished destination and repeats the parent sync. Unexpected existing contents fail closed.

A changed head digest or ETag at the final check aborts publication. A remote update can still occur between that observation and the local rename. The manifest always identifies the selected revision. There is no distributed latest-head guarantee or automatic switchover. A future deployment would need a separate conditional generation switch and retention rules for all old readers and pins. This experiment implements neither deletion nor garbage collection. Build before the existing chain and WAL limits are exhausted. Allow room for the entire new base and bounded in-memory verification of all edits.

## Reproduce

```sh
ASTRA_LAYER_BIN=/path/to/astra-layer ASTRA_PACK_BIN=/path/to/astra-pack \
  python3 -IB labs/layer_sync/test_checkpoint.py -v
```

Six tests passed on macOS arm64 using Blood 0.0.25 binaries and synthetic in-memory storage. For 32 overlapping 4 KiB edits in separate packs, creation fetched two heads and 32 packs, totaling 134,464 body bytes with zero remote writes. Fresh peers recovered pins 7 and 32, and the new generation accepted an independent first edit. Tests also cover a corrupt parent, divergent local writes, head advancement, ownership conflicts, damaged output and real process exits during file sync, before rename and immediately after rename. Process exit tests do not simulate power loss.
