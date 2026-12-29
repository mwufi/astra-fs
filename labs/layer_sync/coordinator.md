# Durable layer uploads

This laboratory module connects one private ALOG/02 log to a conditional
APACK01 mirror. Live publication reads the current ref and immutable layers.
It never lists, creates, reads or deletes optional snapshot names.

## Enrollment and normal operation

Use an owner-controlled local root with an initialized native layer, a trusted
exporter and a mirror configured with the trusted ABASE01 fingerprint and
exact file sizes. Use the same endpoint, bucket and workspace prefix for the
lifetime of this queue. Disable SDK retries for conditional writes.

```python
from labs.layer_sync import coordinator, publish

mirror = publish.Mirror(client, bucket, prefix, base=base, sizes=sizes)
outbox = coordinator.Coordinator(root, exporter, mirror)
outbox.initialize()  # Once, while the local log and remote head are empty.
# After a local write and sync, or after restarting with the same root
progress = outbox.publish_next()
```

For a populated workspace, replay the verified chain into a fresh private
layer and call `initialize(expected=selected_digest)` once. Enrollment compares
the exact ordered edits with the selected live chain. It refuses a different
head, a partial replay or an existing record. Never reset the cursor to the
current file length on restart. Reopen the same root and call `publish_next()`.

Each call publishes at most one interval. It returns the digest, sequence,
exclusive acknowledged log byte position and a `behind` flag. A subsequent
call can pick up later local writes. Concurrent local uploaders receive
`BlockingIOError`. The native writer can continue appending synced batches.

## Ordering and conflicts

1. Under the local upload lock, validate the root, log identity and acknowledged
   prefix. Read the sealed log boundary under the native shared lock.
2. Before an object write, persist the previous digest, validator and sequence,
   byte interval, log prefix hashes and expected APACK01 digest. The owner-only
   `.layer-upload-v1` record uses file sync, atomic replacement and directory
   sync. Keep it and its separate lock with the log.
3. After a crash, re-export that exact interval with the original parent and
   sequence. Send only under the original condition. Confirm the exact stored
   bytes and live ancestry before advancing the local cursor.
4. If a peer advanced after this upload won, acknowledge only the verified
   ancestor and return `behind=True`. A divergent winner raises
   `publish.Conflict`. Preserve the original local root, reconcile later edits
   against a fresh replay and enroll that new root separately. Never rebind a
   stale interval to a newer parent.

## Limits

This is a bounded prototype. It hashes log prefixes, re-exports frozen edits,
reads back published packs and can fetch a whole chain for enrollment or
recovery. APACK01 identifies logical bytes and ancestry. Identical edits under
the same parent and sequence are indistinguishable across writers. This
requires coherent immutable storage, stable local filesystem identities and
trusted local state. It does not detect rollback of the whole workspace.
Retain all reachable ancestors and protect in-flight packs during collection.
Deleting the local queue, log rotation, production power-loss qualification
and merging divergent edits are outside this module.

## Offline checks

```sh
ASTRA_LAYER_BIN=/absolute/path/to/layer \
ASTRA_PACK_BIN=/absolute/path/to/layer_sync \
python3 -IB labs/layer_sync/test_coordinator.py
```

The tests use temporary local roots and a process-shared SQLite object
fixture. They terminate uploader subprocesses with SIGKILL at the intent,
pack, ref and acknowledgment boundaries, then restart with fresh clients.
