# Scrubbing a 2 GiB timeline on Apple Silicon

**Keep bounded read-ahead for continuous playback. Prefer demand reads for short, paused scrubs.** The existing four-page burst saved 92 pack GETs during one second of continuous samples. When every jump ended exactly as that burst began, it saved zero GETs and transferred 75% more data. Keep the current cache size and seek reset. A paused-scrub setting would need validation with actual player requests before changing the release.

## Measurements

The Mac ran the native v1 engine from `ed66df8` with a loopback gateway and a synthetic store. Each cell gives **demand → read-ahead**. Both runs had identical data traffic.

| Trace | Pack GETs | Pack MiB | Local ms | With 4 ms per GET, ms |
|---|---:|---:|---:|---:|
| Cold seek to 111 s | 1 → 1 | 0.875 → 0.875 | 30.0 → 27.5 | 49.1 → 32.2 |
| 12 back-and-forth scrubs | 0 → 0 | 0 → 0 | 1.0 → 0.9 | 2.2 → 0.9 |
| 256 consecutive 64 KiB samples | 128 → 36 | 16 → 16.375 | 161.4 → 106.4 | 998.3 → 283.2 |
| 12 jumps of mixed length | 48 → 38 | 6 → 7.75 | 47.6 → 47.6 | 296.0 → 247.4 |
| 12 jumps cut at four pages | 48 → 48 | 6 → 10.5 | 43.3 → 69.4 | 300.0 → 408.4 |
| Four sparse 4 KiB reads | 5 → 5 | 0.625 → 0.625 | 4.1 → 5.2 | 29.9 → 32.0 |

- Cold seek requested 768 KiB starting 37 bytes into a page. Both policies fetched seven pages and 646,702 extra metadata bytes. Their work was identical. Treat timing differences in this phase as startup noise.
- Mixed jumps requested 48 KiB in each of 1, 2, 3, 4, 6 or 8 successive pages before seeking. Read-ahead saved ten GETs, but fetched 1.75 MiB extra and increased the delayed run's per-sample p95 from 6.48 to 8.17 ms.
- Sparse probes touched the beginning, end, middle and quarter mark. One crossed a pack boundary. The 16 KiB requested cost 640 KiB of verified pack data, **40× amplification** under both policies.
- A 65 MiB sweep filled both Swift caches to exactly 64 MiB of retained payload. Revisiting the cold seek then cost one GET. The maximum reported Swift driver RSS across both runs was 76,873,728 bytes. The OS measures resident memory separately from logical cache occupancy. This excludes the gateway, native reader and synthetic store processes.

## Edits and immutable pins

Two successive v1 patches wrote 8 KiB across a verification boundary and then replaced the middle 4 KiB. Together they read 264 KiB from three pack GETs and wrote 12 KiB in two pack PUTs. The second save reused the carved ranges. Total pack reads were 22× the 12 KiB input, writes 1×. Index and commit traffic mattered more here, with about 1.31 MB of metadata reads and 1.32 MB of metadata writes. The counters exclude ref CAS operations and wire overhead.

The gateway rejected the second patch replayed against its stale base. After a gateway restart the benchmark read the edited region and 32 guard bytes on each side at the original pin, the intermediate pin and the final head. All three matched their expected bytes.

## Reproduce

Run on Apple Silicon with Swift, Python 3.10+ and the native binary. The recorded runs used macOS 27.3.1, Swift 6.4.4, Python 3.12.8 and Blood 0.0.25.

```sh
work=$(mktemp -d /private/tmp/astra-scrub.XXXXXXXX)
bash scripts/check-blood-mac.sh --emit-binary "$work/drift"
python3 -IB tests/bench_scrub.py --binary "$work/drift" --delay-ms 0 > "$work/local.json"
python3 -IB tests/bench_scrub.py --binary "$work/drift" --delay-ms 4 > "$work/4ms.json"
```

The [script](../../tests/bench_scrub.py) compiles the repository's Swift `VideoPages` and `VideoReadAhead`. Demand clears sequential history on each miss. Read-ahead keeps that history until an explicit seek. Both use the same 128 KiB page LRU, eight-page request limit and actual v1 range replies. Each policy gets fresh Swift, gateway and native reader caches. The script checks every returned sample, compares gateway counters with measured traffic and rejects inconsistent per-phase operation counts or bytes across rounds.

The timeline maps 128 seconds at 16 MiB/s to 128 distinct v1 packs. It derives each verification frame from its index on demand. The script measures serial byte requests, including IPC, verification and synthetic pack generation. The [local results](scrub-mac-local.json) and [delayed results](scrub-mac-4ms.json) report the median of four rounds with alternating policy order. The delay is an extra sleep per pack GET. Elapsed time sums the timed requests in each phase, excluding the comparison with expected bytes. The p95 is the median of per-round nearest-rank percentiles. Times depend on machine load.

`range_amp` divides v1 response bytes by requested sample bytes. `pack_amp` does the same for storage pack bytes. These layers overlap, so keep them separate. A single HTTP range can cross two packs. Metadata counts and timings can vary across independent fixture builds.

This is a byte trace with no media decoding, audio scheduling, cancelled requests or live network. For actual movie seeks see the [private R2 measurements](../PRIVATE-R2.md).
