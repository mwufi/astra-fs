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
