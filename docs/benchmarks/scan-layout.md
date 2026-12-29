# Interleaved reads and short seeks

Tracking scans per path reduced logical pack GETs in all five layouts when two clips alternated pages. The earlier adapter tracked only the last path, so each switch interrupted the scan. The [revised helper](../GATEWAY-RANGES.md#read-ahead-in-the-mac-r2-helper) also waits one more page after a seek. A short read from byte zero can still fetch unused data.

Each cell gives **median pack GETs and median pack bytes** across five seeds. The earlier and revised columns enable read-ahead. Each logical page is 128 KiB. Demand results matched across revisions.

| Cold trace | Demand | Earlier | Revised |
| --- | ---: | ---: | ---: |
| Alternate A and B, 16 MiB total | 132 · 16 MiB | 132 · 16 MiB | 31 · 16 MiB |
| Scan A, 8 MiB | 67 · 8 MiB | 15 · 8 MiB | 15 · 8 MiB |
| Scan B, 8 MiB | 67 · 8 MiB | 17 · 8 MiB | 17 · 8 MiB |
| Aligned 4 MiB control | 32 · 4 MiB | 6 · 4 MiB | 6 · 4 MiB |
| Three pages from zero | 3 · 384 KiB | 3 · 1,024 KiB | 3 · 1,024 KiB |
| Three pages from 768 KiB | 3 · 384 KiB | 3 · 1,280 KiB | 3 · 384 KiB |
| One page across an unaligned chunk boundary | 2 · 194,593 B | 2 · 194,593 B | 2 · 194,593 B |

Across the five interleaved scans, total GETs fell from 665 to 154. Each revised scan read exactly 16 MiB. All one- and two-page probes and the three-page seek from 768 KiB matched demand in every revised run. A 128 KiB page crossing a chunk boundary still cost 145,998–237,116 bytes because verification frames restart at each chunk.

## Reproduce

Use the same absolute `DRIFT_BIN` path from both checkouts, `4f6777b` (earlier) and `b90a894` (revised). The recorded runs used Apple silicon, Python 3.12.8 and the development Blood binary with `640ac3e` (SHA-256 `361e61237bd17a29798dcc076f512a14ec7cefa09664833a0e0da1eb52c39aa0`).

```sh
for seed in 1 3 5 7 9
do
    python3 -IB tests/bench_scan_layout.py --bin "$DRIFT_BIN" --mib 16 --seed "$seed"
done
```

The [benchmark](../../tests/bench_scan_layout.py) pushes two 8 MiB clips using the seed and its successor, plus one aligned control. Each trace starts a fresh native reader and cache, checks every returned byte and subtracts metadata-only startup counters. These are local directory-store operations. The benchmark measures neither network traffic nor playback latency.
