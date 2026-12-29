# Optional named layer snapshots

Ordinary publication and replay never consult history. A pin adds one object
at `pins/<name>` under the mirror prefix. Its entire body is the 32 raw bytes
of a published APACK01 digest. Names are case-sensitive ASCII matching
`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`. Pins have no update or delete operation.

## Pin and read a separate copy

Use a scoped `publish.Mirror` with conditional creates, consistent reads and
SDK retries disabled. Keep the selected digest for retries. Each peer must
derive its own trusted ABASE01 fingerprint and integer file ID to byte length
mapping from the same immutable base files.

```python
from labs.layer_sync import apply, history
from scripts.layer_client import Layer

selected, _ = mirror.load()
receipt = history.pin(mirror, "review-01", base, sizes, expected=selected)

# Later, even after more writes, use a fresh private root containing only base/.
snapshot = history.resolve(peer, "review-01", peer_base, peer_sizes, expected=receipt)
with Layer(binary, fresh_root) as destination:
    apply.apply_edits(destination, snapshot.edits)
```

`pin` selects the head observed by `Mirror.load()`. The head can advance
between that read and the single `IfNoneMatch="*"` PUT. A successful write,
a conditional conflict or a lost reply requires readback of the exact digest.
If confirmation fails, retry with the same name and `expected=selected`.
After head advancement this can only confirm an existing matching pin.
A different binding raises `publish.Conflict`. Without `expected`, a new
invocation selects the head at its own read.

`resolve` reads the pin independently of `refs/layer` and hands its digest to
`apply.verify_chain`. Supply the saved receipt to detect substitution of
another valid revision. Without a receipt, the name relies on the storage
namespace enforcing immutability. Both operations fetch the entire chain
back to the base and verify hashes, sequence, parents, fingerprint and write
ranges before returning. Receiver limits apply across the chain, up to 128 MiB
and 65,536 edits with 1 byte to 4 MiB per edit. All ancestor objects must
remain available. Only ordered logical edits cross hosts. Treat a destination
with a failed write or sync as unusable.

## Offline checks

```sh
python3 -IB labs/layer_sync/test_history.py
ASTRA_LAYER_BIN=/absolute/path/to/astra-layer \
ASTRA_PACK_BIN=/absolute/path/to/astra-pack \
python3 -IB labs/layer_sync/test_history.py
```

Both commands use synthetic storage. The first skips native replay. With
just the layer binary the test replays fixture packs on two fresh peers.
With both binaries it exports three synced batches from a private native
writer, pins the second, publishes the third and reopens both peers to check
distinct bytes. Tested with Blood 0.0.25, layer `fbc3100` and exporter
`5cfcf00`. The older exporter at `58d5bd8` rejects the ALOG/02 WAL header.
