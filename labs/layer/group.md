# Grouping concurrent local barriers

[GroupLayer](../../scripts/layer_group.py) is an opt-in client for threads sharing one [native writer](main.blood) and a private local root. It inherits [Layer](../../scripts/layer_client.py)'s constructor, context manager, read, write, size, sync and close API. Select it explicitly in a local client.

```python
from scripts.layer_group import GroupLayer

with GroupLayer(binary, root) as layer:
    layer.write(1, 0, b"edit")
    layer.sync()
```

The first sync caller closes write admission. Writes already admitted finish in the existing pipe lock's order. That caller sends one SYNC immediately after they drain. Other callers joining this barrier wait for its own result, even if the next generation starts before they wake. A late write waits for the result before entering the pipe. There is no timer, background flusher or extra process.

A separate sync still goes to the worker so [the native clean-barrier checks](layer.blood) can detect marker or WAL changes. A close waits for admitted writes and any active barrier, then uses normal STOP semantics. A failed exchange terminates the worker. All joined callers, including a waiting close, get the same error. No retry or STOP can publish a later write on the failed worker. A storage failure can still leave an uncertain batch as described in the [recovery contract](README.md).

The [FUSE adapter](../../scripts/layer_mount.py) defaults to single-threaded callbacks. `--group-sync` enables threaded callbacks and grouped barriers. In the [mounted Linux comparison](../../docs/benchmarks/boat-group-7affd72.md), grouping helped four writers sharing a file in all four pairs, but helped eight writers sharing a file in only one pair.

## Reproduce

Set `ASTRA_LAYER_BIN` to a local ALOG/02 layer executable. From the repository root run the [tests and benchmark](../../tests/test_layer_group.py) in a disposable temporary directory.

```sh
python3 -IB tests/test_layer_client.py
python3 -IB tests/test_layer_group.py
python3 -IB tests/test_layer_group.py --bench
```

The seven grouping tests cover an eight-caller barrier over overlapping edits to two files, late writes excluded from both a fresh observer and crash replay, pending writes at close, a missing initialization marker, an interrupted leader, clean revalidation, read-only use and STOP. In the fault case all eight callers received EIO, the worker exited and replay showed no late edit. A separate test verifies a close already waiting on a failed sync also gets EIO.

## Mac measurements

Darwin 27.3.0 arm64, Python 3.12.8, native binary SHA-256 `ada2af3baa2c8666bf3b2eec6326a2e1f5d78e094e3b0e907f27b440eaf2f612`. The benchmark alternates client order over six paired trials per invocation. Each trial has 64 rounds with a common start. Each thread writes 4 KiB and calls sync. In the rendezvous case all threads also wait for every write to finish before syncing. Immediate callers sync individually as soon as their own write returns.

Adjacent writes overlap by 128 identical bytes. Each round uses fresh offsets, so a final full-file comparison checks every round regardless of pipe order. Each trial kills the writer before STOP, opens a fresh native observer, compares every byte, checks the immutable base and counts [ALOG/02 batches](layer.blood). This exercises process death on a running OS. It does not simulate power loss.

**Eight immediate callers finished 3.62× faster by the ratio of medians.** Grouping won all 12 pairs and reduced median dirty batches from 339 to 98. Some threads arrived after admission closed, requiring more than one batch in a round. With a rendezvous, all eight callers shared one SYNC each round. Both clients already produced only one dirty batch per round in that case.

Medians over two invocations, 12 pairs per workload, all 72 trials replayed byte-exactly. Time sums the 64 windows from the first write start through the last sync return. It excludes startup, waiting between rounds and replay. Sync p95 is the median of per-trial p95s. SYNCs count protocol requests. Batches count actual dirty WAL appends.

| Callers | Client | SYNCs | Batches | Time ms | Sync p95 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | Layer | 64 | 64 | 332.09 | 8.38 |
| 1 | GroupLayer | 64 | 64 | 377.57 | 8.46 |
| 8, rendezvous | Layer | 512 | 64 | 397.43 | 8.99 |
| 8, rendezvous | GroupLayer | 64 | 64 | 350.57 | 7.14 |
| 8, immediate | Layer | 512 | 339 | 1,986.07 | 21.34 |
| 8, immediate | GroupLayer | 98 | 98 | 548.65 | 8.76 |

**Keep grouping opt-in.** The single caller saved no barriers and took 13.7% longer at the median. Two grouped runs exceeded 1.4 seconds. Device flush latency and scheduling varied, so the exact cost of the extra Python locking remains uncertain. In an earlier six-pair pilot the rendezvous case was 4% slower despite eliminating redundant clean SYNCs. The consistent win was overlapping write-then-sync work.

<details>
<summary>Individual pairs, Layer / GroupLayer</summary>

| Pair | One ms | Eight rendezvous ms | Eight immediate ms | Immediate batches |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 318.2 / 333.8 | 337.3 / 365.0 | 1868.5 / 499.5 | 354 / 87 |
| 2 | 306.8 / 322.8 | 379.4 / 335.1 | 1815.4 / 537.4 | 336 / 94 |
| 3 | 329.6 / 431.7 | 532.8 / 325.2 | 1597.5 / 559.9 | 326 / 98 |
| 4 | 282.6 / 290.8 | 333.0 / 324.0 | 2630.6 / 437.1 | 346 / 93 |
| 5 | 334.5 / 328.1 | 366.5 / 347.9 | 2000.6 / 711.0 | 334 / 98 |
| 6 | 442.1 / 429.1 | 781.5 / 562.3 | 2027.4 / 873.0 | 337 / 102 |
| 7 | 398.1 / 1529.3 | 884.6 / 733.4 | 3400.2 / 782.7 | 358 / 108 |
| 8 | 364.5 / 660.2 | 468.6 / 325.3 | 1888.5 / 503.1 | 325 / 94 |
| 9 | 417.0 / 421.4 | 464.7 / 430.7 | 1971.6 / 560.9 | 330 / 99 |
| 10 | 322.9 / 1428.3 | 402.3 / 339.1 | 1745.7 / 499.0 | 341 / 92 |
| 11 | 465.9 / 315.5 | 392.6 / 368.4 | 3103.7 / 567.4 | 352 / 99 |
| 12 | 306.8 / 291.3 | 343.7 / 353.2 | 3063.2 / 525.2 | 345 / 107 |

</details>
