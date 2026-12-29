# Grouped local fsync on one Boat guest

**Keep grouping opt-in.** With four writers sharing a file, grouping cut median active time from 324.4 to 179.4 ms and helped in all four pairs. Savings ranged from 8.2 to 239.8 ms. With eight writers sharing a file, grouping helped in only one pair. Median active time rose from 243.8 to 307.0 ms and the p95 for a write plus fsync rose from 13.26 to 17.52 ms.

![Single-threaded and grouped local fsync across six workloads. With separate files, grouping won two of four pairs at both four and eight writers.](boat-group-7affd72.svg)

With eight separate files, median dirty WAL batches fell from 40.5 to 35 while median active time rose from 137.7 to 177.9 ms. Both modes can commit several writes together. Batch counts cannot tell us how many device flushes occurred. Grouping also enables threaded callbacks, so this comparison cannot isolate coalescing.

## What was measured

One x86-64 guest reported four CPUs, Linux 7.0.0-44-generic, Python 3.12.3 and fusermount3 3.14.0. Each trial ran 32 rounds of one 4 KiB write and immediate fsync per writer. Active time sums the rounds from first write start to last fsync return. The two one-writer rows repeat the same workload. With only four alternating pairs per case, scheduling noise matters.

The [recorded run](boat-group-7affd72.json) passed verification for 48 trials, 6,656 write/fsync pairs and four failure probes. Fresh readers checked local images before close. This experiment did not test remote publication, power loss or LSVD.

The run logged `Ignoring invalid max threads value 4294967295 > max (100000).` The [adapter](../../scripts/layer_mount.py#L292) selects threading via `nothreads` and sets no thread limit. The ignored value is the 32-bit unsigned representation of −1, consistent with an unset limit. No correctness check failed. The trace does not identify the effective thread count or any timing impact.

## Reproduce

From the repository root, verify the data and regenerate the chart offline.

```sh
set -eu
base=docs/benchmarks/boat-group-7affd72
out=$(mktemp -d)
python3 -IB labs/layer/bench_group_mount.py --verify "$base.json"
python3 -IB labs/layer/bench_group_chart.py "$base.json" "$out/group.svg"
cmp "$base.svg" "$out/group.svg"
rm "$out/group.svg"
rmdir "$out"
```

For a fresh run, follow the [Linux mount procedure](../../labs/layer/group-benchmark.md) at `7affd72f005042741103767f76fb80fe0f69a450` with `--pairs 4 --rounds 32`. The JSON records the driver, adapter and native worker hashes.
