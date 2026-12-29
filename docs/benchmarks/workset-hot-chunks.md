# Expanding a cached scene

Opening District after Lookout read **787,256 bytes in two GETs**, down from 3,934,872 bytes in two GETs. This saves 3,147,616 bytes (80%) on the [generated 85-file world](workset-ed66df8.md). The exported 11 files matched the source digests. The checkout needed only the immutable store and the private cache. The reader never copied from a previous export.

## Why it works

The two already cached terrain tiles occupy 40% of a 3,934,520-byte pack. With one more tile, District selects 60%. The [reader](../../read.blood) now verifies cached chunks before deciding whether to fetch a pack. The remaining tile accounts for 20%, so one request reads its adjacent mesh and map (786,904 bytes). The other reads the 352-byte District layer.

The planner counts the union of misses. A cached child range cannot subtract bytes needed to verify an overlapping cold parent. Repeated physical spans with the same digest share a cache probe. Conflicting digests for an identical span fail checkout. Hits go straight to the private output files. The planner keeps one sorted span list and compacts it in place. It never holds the full set of cached payloads in memory.

At least half the pack missing still triggers a whole-pack read. If the selection itself covers at least half, a ninth disjoint miss also triggers that fallback. This limits a formerly single-GET operation to eight serial ranges. Both decisions are final as soon as the sorted prefix reaches the threshold. The full path checks the pack digest and every selected chunk, including any already written from cache.

**Tradeoff.** In a separate local probe we selected 64 of 128 adjacent 32 KiB files from one 4 MiB pack. With the even files cached, the first implementation made 32 GETs for 1 MiB. The bounded version kept one 4 MiB GET. With eight alternating runs of four missing files it made eight GETs for 1 MiB. At a hypothetical 4 ms fixed cost per request those seven extra GETs would cost 28 ms before accounting for saved bandwidth. Eight is a conservative request limit chosen for this change. Actual network latency was outside the experiment. Selections below half keep their prior range policy, including selections with more than eight gaps.

## Ten trials per build and host

The [recorded runs](workset-hot-chunks.json) compare `ff9e879` with `9f0211e`. Each time pair shows baseline → updated medians in ms. Counts include metadata. Only the expansion changed counters, with cache hits rising from six to ten. The last row includes copying shared files from a previously verified export, as in the original control.

| Checkout or prefetch | GETs | Bytes read | macOS arm64 ms | Linux x86-64 ms |
| --- | ---: | ---: | ---: | ---: |
| District with Lookout cached | 2 | 3,934,872 → 787,256 | 16.116 → 10.651 | 10.782 → 5.641 |
| Full project | 11 | 33,065,007 | 100.921 → 74.916 | 61.145 → 53.097 |
| Cold Lookout | 6 | 3,162,760 | 25.066 → 20.172 | 8.159 → 6.960 |
| Hot Lookout | 0 | 0 | 10.192 → 8.651 | 5.754 → 4.373 |
| Prefetch Lookout packs | 5 | 11,819,056 | 28.899 → 22.840 | 18.795 → 17.071 |
| Lookout after prefetch | 0 | 0 | 16.482 → 14.101 | 13.846 → 13.912 |
| Cold District | 7 | 5,523,546 | 29.019 → 21.977 | 12.688 → 12.396 |
| Three new files plus eight local copies | 2 | 787,256 | 10.143 → 9.273 | 4.992 → 3.956 |

Both builds ran against local directory stores in separate runs on shared hosts. The OS page cache stayed enabled. Timing includes process startup, cache use and file creation. The full checkout and prefetch controls also moved in time, so use the repeatable GET and byte differences to assess the reader change. No renderer, mount or live cloud account participated.

## Reproduce

Run the unchanged [scene benchmark](../../tests/bench_asset_workset.py) from each checkout with Blood 0.0.25 and Python 3.11 or newer.

```sh
export BLOOD_CPU=generic BLOOD_TOOLCHAIN=local BLOOD_DAEMON=0
blood check
blood test --release --engine native
blood build --release -o drift
python3 -IB tests/bench_asset_workset.py ./drift --trials 10 > workset.json
```

The four runs share the exact `files`, `packs` and `logical_bytes` values in [the original fixture](workset-ed66df8.json). The results reference that file by SHA-256 and retain the separate binary digests, pins, plans, counters, samples and stale checks. Commit IDs vary on capture. Each run checked the exported names and file hashes, two cold previews, stale edits and a conflicting writer. The [native tests](../../reader_tests.blood) cover the half-pack and eight-range boundaries, cache damage, overlapping and duplicate spans, and cleanup on a rejected locator.
