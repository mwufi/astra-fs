# Taking turns on two native layer peers

The optional [layer coordinator](../../labs/layer_sync/coordinator.md)
can now receive a peer's verified changes and publish the next edit from
the same root. Production v1 is outside this experiment.

Run the [exchange tests](../../tests/test_layer_exchange.py) and the
[crash tests](../../labs/layer_sync/test_coordinator.py) with native
Blood layer and pack binaries.

```sh
export ASTRA_LAYER_BIN=/path/to/layer ASTRA_PACK_BIN=/path/to/layer_sync
python3 -IB tests/test_layer_exchange.py -v
python3 -IB labs/layer_sync/test_coordinator.py -v
```

## Observed on macOS ARM

The peers used separate base inodes and an in-memory conditional store.
Fresh read-only processes checked the durable bytes. Both WALs kept their
original inodes throughout the exchange.

| Sequence | Sender | Pack bytes | File 2 | File 10 |
| --- | --- | ---: | --- | --- |
| 1 | A | 123 | `A23456789` | `abXXefgh` |
| 2 | B | 122 | `AB3456789` | `abXYefgh` |
| 3 | A | 105 | `ABC456789` | `abXYefgh` |

1. A published two synced writes and pinned sequence 1 as `review`.
2. B used `safe_replay.receive` on a fresh root and enrolled once with
   `initialize(expected=first.digest)`. B changed both files and published
   only those two writes.
3. A called `refresh(layer_binary, expected=second.digest)`. It fetched
   the missing pack once. The next publication contained only A's new byte.
4. B refreshed to sequence 3. The original pin still restored sequence 1.
   Retrying the pin with its saved digest succeeded and retargeting failed.

At `700ecd6`, sending and receiving maintained separate progress. An upload
left the receiver's receipt stale, and a standalone receive left the upload
cursor stale. On an enrolled root, use `refresh` to advance both together.
The tests retain the standalone case to ensure a coordinator still refuses
unaccounted local changes.

## Recovery boundaries

The SQLite-backed tests killed the receiving process after the durable
intent, mid-write, before acknowledgement and after acknowledgement.
Each retry left exactly one additional batch. Local edits of the same length
but different content blocked recovery. A verified newer descendant marked
the receipt behind and required another refresh before publication.

These checks cover process interruption on the tested filesystem. They
do not establish power-loss durability or resolve divergent offline edits.
