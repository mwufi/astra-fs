# Can two layer peers take turns writing?

At `700ecd6`, **a fresh peer can take over, but an enrolled peer cannot
switch directions in place**. This experiment covers the optional
[portable layer lab](../../labs/layer_sync/coordinator.md). Production v1
is outside its scope.

Run the [reproduction](../../tests/test_layer_exchange.py) with native
Blood layer and pack binaries. Both tests use independent temporary base
files, an in-memory conditional store and fresh read-only processes to
check durable bytes. Passing tests confirm the current handoff limits.

```sh
ASTRA_LAYER_BIN=/path/to/layer ASTRA_PACK_BIN=/path/to/layer_sync \
  python3 -IB tests/test_layer_exchange.py -v
```

## Observed on macOS ARM

A synced two writes and published sequence 1. B replayed it into a fresh
root and enrolled using `initialize(expected=first.digest)`. B changed both
files, overwriting one of A's bytes. Its sequence 2 pack contained only B's
two writes and named A's digest as parent.

| Root | Sequence | Local WAL bytes | File 2 | File 10 |
| --- | ---: | ---: | --- | --- |
| A after publishing | 1 | 235 | `A23456789` | `abXXefgh` |
| B after publishing | 2 | 429 | `AB3456789` | `abXYefgh` |
| Fresh A after replay | 2 | 333 | `AB3456789` | `abXYefgh` |

A's 123-byte pack and B's 122-byte pack replayed as one batch on fresh A.
The same revision can therefore have different local byte cursors.

* **Send then receive.** A's `publish_next()` returns `Progress`.
  `safe_replay.receive()` needs a trusted local `Receipt`. A's previous
  receipt predates its own write, so replay correctly rejects a changed WAL.
* **Receive then send.** In a separate run, A published both revisions.
  Enrolled B advanced from 1 to 2 with a head GET and one pack GET. B's
  outbox stayed at 1. Publication failed both before and after another
  local edit. The edit remained local. Re-enrollment raised `FileExistsError`.
* **Pins.** The sequence 1 pin survived the handoff. Retrying its original
  digest succeeded, retargeting failed and restoring it reproduced A's
  earlier bytes. Normal exchange made no pin requests.

Preserve the old root and any unpublished edits. A fresh replay followed by
first enrollment works. Never delete the upload record, synthesize a receipt
from the current seal or reset the cursor to EOF.

## Smallest proposed API

Add one lab method, `Coordinator.refresh(layer_binary, *, expected)`. Use
the existing upload lock and native writer lock. Reject pending uploads,
local bytes beyond the acknowledged cursor, a changed prefix or a fork.
Verify the incoming suffix from the acknowledged digest and sequence.
Record the selected head, validator and import intent durably before one
native sync. After success, advance the upload cursor, prefix, remote
validator and trusted replay receipt together. Derive the receipt for local
publications at their exact acknowledged boundary as well.

On restart, verify any newly appended logical edits against the recorded
suffix before acknowledging it. Stop on ambiguity. A bare conversion from
`Progress` cannot prove which local writes were acknowledged.
