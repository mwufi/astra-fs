# File identity across immutable roots

This executable v2 design models a single authority that atomically publishes a new namespace root for each accepted change. The current Blood layer binds a fixed numeric file to local metadata. APACK01 connects logical edits to a base and chain. Neither supplies the lifetime of a name across deletion and recreation. This experiment leaves both formats unchanged.

## Proposed rules

| Value | Lifetime and use |
| --- | --- |
| Root token | A unique workspace epoch and a monotonically increasing serial. Persist the serial in the live root even when empty. A stale name mutation fails before touching the namespace. |
| File identity | Workspace epoch and serial of the successful create. Rename keeps it. Recreating a name allocates another identity even with identical bytes. |
| File revision | Serial of creation or latest accepted write. Every linked write advances it, including a same-byte save. A pure rename leaves it intact. |
| Open handle | A distinct local token per open. Handles for one identity share its bytes. Close or process restart invalidates the token. |
| Draft | Original file identity, observed revision and proposed bytes. The client keeps this independently until it confirms publication or explicitly resolves a conflict. |

A rename that overwrites a destination removes its old binding and moves the source in one root change. Open handles to the displaced file continue sharing private bytes. The same rule covers unlink. Writing those bytes cannot change the live root or recreate a name. Last close releases them.

After reconnect, compare the draft with the latest linked identity and revision in the same atomic step as publication. A draft can follow a rename even when another file now uses the old path. A competing write, deletion or replacement raises `Conflict` with the original draft intact. Recovery can explicitly create a separate file. For create, unlink or rename prepared remotely, pass the observed `expected=root.token`. Omitting the token represents a synchronous operation at the authority.

## Properties and limits

```sh
python3 -IB labs/layer/identity/test_identity.py -v
```

The reference uses Python object references and a new version token per write. Sixteen deterministic traces of 200 operations run twice, with previous roots discarded and retained. The tests compare visible bytes, bindings, open handles, detached state, revision changes and draft outcomes after each operation. They also check saved roots for mutation and compare final roots. A restart copies only the live root. The caller retains pending drafts.

The model assumes trusted, unbounded serials, one linearized publisher and one flat directory of regular files. Production needs conditional publication, crash-safe storage for the root and drafts, and protection against issuing an old identity after rollback, counter exhaustion or competing offline allocations. A checkpoint must preserve live identities and the allocator or deliberately start a new epoch that rejects old drafts. Optional pins cannot be required for allocation or conflict checks.

The tests simulate restart in memory. They do not prove persistence, concurrent locking, lost-reply deduplication, merge policy, permissions, hard links or mount behavior. Closed handles and detached bytes do not survive restart. Uncertain writes require separate reconciliation.

## What v1 can distinguish

The local Astra FS 0.7.1 Blood CLI wrote a synthetic five-byte regular file. A create, an identical `apply replace` from the same source and a delete followed by a create yielded three different commits with identical file metadata, timestamps and locators. Two creates in one transaction also shared all file fields. A same-byte `patch` advanced the commit and issued zero pack PUTs. Duplicate exclusive creation failed and stale-base patches exited 3, even after an unrelated create.

The model agrees on file bytes and exclusive creation. It treats a regular replacement as a write and a delete/create pair as a new lifetime. It can accept a draft after an unrelated create by rechecking identity and revision at the authority. V1 checks the branch base. This experiment cannot recover lifetime identity from v1 file rows. Import into a new epoch would require fresh IDs and invalidation or explicit reconciliation of old drafts.

## Isolated Blood field experiment

[codec.blood](codec.blood) encodes a regular file's birth and last write revision. Assume a trusted enclosing root with one workspace epoch and durable high-water serial. A possible 16-byte epoch plus 8-byte counter would cost 24 bytes once per root. Those fields are outside this codec. A batch must allocate consecutive serials to distinct operations and commit the new high-water mark with the root. Reusing a single publication number for multiple creates would collide.

The first canonical unsigned LEB128 integer is twice the birth serial plus one if the file was written since creation. Only in that case a second integer stores the positive difference between revision and birth. The decoder consumes exactly one field and enforces `1 <= birth <= revision <= serial <= 2^63 - 1`. It rejects overlong integers, overflow, truncation and trailing bytes. The caller must bind the epoch, validate uniqueness across files and refuse exhaustion.

| Operation in the native CLI comparison | Birth | Revision | Field hex |
| --- | ---: | ---: | --- |
| Create | 1 | 1 | `02` |
| Same-byte replacement | 1 | 2 | `03 01` |
| Delete then recreate | 4 | 4 | `08` |
| Changed patch | 4 | 5 | `09 01` |
| Same-byte patch | 4 | 6 | `09 02` |

The native Blood test encoded and decoded 10,000 sequential births, then rewrote each once in creation order. The fields totaled **21,746 bytes** initially and **41,746 bytes** after the writes. Two fixed u64s would take 160,000 bytes in either case. Variable fields take 1–19 bytes, require decoding and can exceed that fixed width for large serials. These counts exclude framing, compression, lookup indexes and root metadata. V1 adds zero such bytes. No existing format or mount consumes the experimental field.

### Reproduce

Run inside `labs/layer/identity` with Blood 0.0.25 and an absolute path to a trusted v1 `drift` binary. The comparison uses a temporary local store. Without both binary paths the three CLI tests skip.

```sh
blood check
blood test --release --engine native
blood build --release -o /path/to/scratch/stamp
DRIFT_BIN=/path/to/drift ASTRA_STAMP_BIN=/path/to/scratch/stamp \
    python3 -IB -m unittest discover -s . -v
```
