# Reading across a cut on a mounted Mac drive

The candidate finished the first pass sooner in all [six pairs](mac-editor-cut.json). It fetched the same 8 MiB in **18 pack GETs instead of 64**. The median of the six per-run p95 read times changed little, from 94.5 to 93.6 ms.

| Phase | Application reads | Pack GETs, release → candidate | Pack bytes each | Release, ms | Candidate, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| First pass | 128 × 64 KiB | 64 → 18 | 8 MiB | 5,874.42 | 1,679.74 |
| Immediate replay | 128 × 64 KiB | 0 → 0 | 0 | 0.62 | 0.59 |
| Stopped seek | 3 × 128 KiB | 3 → 3 | 384 KiB | 274.71 | 279.72 |

Times are medians of summed `pread` durations per phase. Counts and byte totals held across all pairs. The harness alternated between two synthetic clips, reading A sequentially and B in 1 MiB segments starting at 0, 1, 6 and 2 MiB. After replaying the edit, it read three cold pages of A starting at 4.75 MiB and stopped after the page beginning at 5 MiB. It checked every byte.

Each run used a fresh NFS mount and Moto workspace on the same Mac, with 80 ms added per pack GET and no bandwidth cap. Replay includes macOS caching. This comparison covers the complete adapter revisions. It did not run Premiere or contact R2.

## Reproduce

Use Python 3.10+, boto3 and Moto 5 on macOS. Set `DRIFT_BIN` to the absolute path of one 0.7.2 build 14 native executable for all 12 runs. The JSON records both source revisions and omits the binary digest.

Extract separate Git archives of `3c91fcc` (release) and `1e1bc31` (candidate). Copy the candidate [harness](../../mac/Drive/bench_media_reads.py) into both at the path below. Run once per archive per pair, alternating which goes first for six pairs, starting with the release.

```sh
python3 -IB mac/Drive/bench_media_reads.py --delay-ms 80 --mount --interleaved
```
