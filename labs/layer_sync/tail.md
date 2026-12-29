# One conditional PUT for a small portable save

This is an isolated experiment. Keep the existing publisher for individually
durable revisions and immediate pins. The tail helps when peers need to see
several small saves between named revisions. There is no gateway integration.

## Protocol

Use a dedicated prefix with one writer protocol, strong conditional PUTs,
consistent GETs, immutable packs and SDK retries disabled. Retire legacy
**writers** before enabling the tail. Existing readers and pins continue to
use the last flushed `refs/layer`. There is no atomic transaction across keys.

* `refs/tail` is at most 65,536 bytes. Its body is eight bytes `ATAIL01\n`,
  one flag byte (0 open, 1 sealed), one complete APACK01, then the raw
  SHA-256 of all preceding bytes. A pack has at most 65,495 bytes here.
  Fifteen 4 KiB edits fit. Flush before overflowing. A single larger edit
  that cannot fit is outside this experiment.
* A save exports the cumulative synced range since the last flush. Keep the
  same starting WAL cursor, immutable parent and sequence while the ending
  cursor grows. The Blood exporter already supports this. Each replacement
  must include every earlier edit byte in order. Only the count changes in
  the APACK header. Tentative digests can change at the same sequence.
* The first save uses `IfNoneMatch="*"`. Subsequent saves use the observed
  tail ETag with `IfMatch`. A warm save needs one PUT. A warm observer uses
  one bounded GET and verifies the envelope, fingerprint, sequence, ranges
  and previously seen prefix. Crossing a flush also fetches unseen immutable
  ancestors. On first use an absent tail adds a legacy head lookup. A cold
  reader verifies the chain from the base. Receiver budgets of 128 MiB and
  65,536 edits apply to the whole chain including the pending pack.
* Flush conditionally seals those exact bytes before calling the unchanged
  `Mirror.publish`. This prevents a concurrent append from being stranded on
  the old parent. A peer can finish a sealed flush after a crash. If the
  legacy head already matches, verify the immutable object. A different
  legacy predecessor stops promotion. The next save replaces the sealed
  object only after confirming promotion, using the promoted digest and
  next sequence. Keep the acknowledged cursor until flush succeeds.
* After a lost reply, compare the verified object with the exact candidate.
  Retry only after observing the original state or a definite throttle.
  Conditional retries reuse the same bytes and validator, up to three PUT
  attempts per tail change. A different winner, even a longer cumulative
  batch, cannot silently rebase the save. A failed confirmation leaves the
  outcome uncertain. Reload before deciding whether to retry.

Use a separate `Tail` per observer with a trusted ABASE01 fingerprint and
size table. Keep the previous observation and exact bytes for retries.

```python
from labs.layer_sync import history, tail

writer = tail.Tail(mirror, base, sizes)
head = writer.load()
if head.sealed:
    head = writer.flush(head)  # confirm or complete a prior promotion
head = writer.save(cumulative_apack, head)
durable = writer.flush(head)
receipt = history.pin(mirror, "review", base, sizes, expected=durable.digest)
saved = history.resolve(peer_mirror, "review", base, sizes, expected=receipt)
```

One observed pack represents **all** edits after its anchor. Replay it once on
an isolated copy of that anchor. An open tail overwritten before flush has
no independently retrievable revision. Always flush before naming and retain
the selected digest on pin retries. The checksum detects damage. Storage
permissions must prevent deletion, unauthorized replacement and rollback
for clients without an earlier observation.

## Simulated network cost

Run `python3 -IB labs/layer_sync/test_tail.py --simulate`. The model charges
each request one round trip plus its body at 10 MiB/s in either direction.
RTTs of 40, 80 and 150 ms are synthetic scenarios. No live R2 measurements
or credentials were used. Each save writes one 4 KiB edit and a peer reads
it before the next save. The existing mirror uses its default verification
GET. Both paths include one final `history.pin`. The tail also includes the
seal, legacy head lookup and normal immutable publication. The initial writer
lookup, local export, CPU, TLS, headers and application time are excluded.

For 12 saves at 80 ms RTT, without throttling, median save / peer read time
was 240.8 / 160.4 ms for the mirror and 82.6 / 82.6 ms for the tail. The
tail flush cost 414.2 ms. Pin verification fell from 1,204.8 to 324.7 ms
because it traversed one immutable pack instead of twelve.

| Saves | RTT | Same-key limit | Mirror total | Tail total | Requests, mirror / tail | Body bytes, mirror / tail |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: |
| 1 | 80 ms | off | 0.722 s | 0.882 s | 9 / 11 | 16,960 / 25,451 |
| 12 | 40 ms | off | 3.019 s | 1.400 s | 75 / 33 | 202,464 / 842,465 |
| 12 | 80 ms | off | 6.019 s | 2.720 s | 75 / 33 | 202,464 / 842,465 |
| 12 | 150 ms | off | 11.269 s | 5.030 s | 75 / 33 | 202,464 / 842,465 |
| 1 | 80 ms | on | 0.722 s | 2.088 s | 9 / 12 | 16,960 / 29,692 |
| 12 | 80 ms | on | 19.274 s | 17.215 s | 86 / 45 | 202,816 / 1,209,981 |

The limited model follows the [storage check](../../docs/STORAGE-CHECK.md)
assumption of one accepted write per key per second. Requests run back to
back. A rejected PUT costs the full transfer and triggers the existing
backoff with deterministic 125 ms jitter. Twelve saves caused 11 mirror
429s and 12 tail 429s, including the seal. The 55% time reduction without
throttling shrank to 11% with throttling. Repeatedly sending the growing
prefix increased bytes 4.2× and 6.0× respectively. Favor fewer publications
when intermediate peer visibility is optional.

## Offline checks

```sh
python3 -IB labs/layer_sync/test_tail.py
DRIFT_TEST_MOTO=1 ASTRA_LAYER_BIN=/absolute/path/to/astra-layer \
  ASTRA_PACK_BIN=/absolute/path/to/astra-pack python3 -IB labs/layer_sync/test_tail.py
```

The optional checks use loopback Moto and synthetic private native roots.
They cover cumulative export across two SYNCs, flush, pin and cold replay.
