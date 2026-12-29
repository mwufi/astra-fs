# Optional history cost per five synced writes

**One final pin added eight object requests. Pinning every write added 30.** All three policies published identical APACK01 bytes at each write size. Ordinary publication used 15 requests with zero history access.

| Host | Write | Pins | WRIT + SYNC | Export | Mirror.publish | Pin | Total | Per operation |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mac arm64 | 4 KiB | off | 21.2 | 188.1 | 38.7 | 0.0 | 255.6 | 48.5 |
| Mac arm64 | 4 KiB | every | 23.7 | 181.6 | 34.1 | 45.3 | 282.8 | 56.5 |
| Mac arm64 | 4 KiB | end | 22.5 | 182.0 | 34.7 | 11.9 | 253.3 | 48.2 |
| Mac arm64 | 16 KiB | off | 22.0 | 181.7 | 36.4 | 0.0 | 240.9 | 48.3 |
| Mac arm64 | 16 KiB | every | 21.8 | 188.5 | 40.7 | 56.7 | 302.7 | 60.3 |
| Mac arm64 | 16 KiB | end | 23.0 | 179.7 | 32.4 | 10.3 | 244.0 | 48.5 |
| Linux x64 | 4 KiB | off | 14.3 | 223.2 | 94.7 | 0.0 | 338.3 | 68.5 |
| Linux x64 | 4 KiB | every | 13.2 | 218.1 | 87.2 | 150.5 | 468.8 | 97.8 |
| Linux x64 | 4 KiB | end | 13.1 | 213.0 | 87.2 | 46.4 | 359.4 | 62.5 |
| Linux x64 | 16 KiB | off | 23.3 | 227.2 | 92.9 | 0.0 | 343.8 | 67.5 |
| Linux x64 | 16 KiB | every | 12.1 | 220.0 | 76.0 | 151.6 | 455.6 | 91.5 |
| Linux x64 | 16 KiB | end | 13.8 | 228.7 | 97.7 | 44.4 | 395.7 | 68.6 |

Times are milliseconds. Each phase and total is the median of three five-write trials. The last column is the median of all 15 individual operations, so it can miss the single final pin. Totals include validation. Independent medians need not sum. Scheduling varied, especially on the shared Linux VM. Use the timed pin column to isolate history cost. [Trial totals and per-sequence pin medians](history-cost.jsonl) include both hosts.

**Every export recomputes the fingerprint over the full 64 MiB base under the root**, including the untouched 32 MiB file. Export also starts a process and validates the full WAL. These costs apply with history off. Each pin reads the head, reads and verifies the entire chain, conditionally creates a 32-byte name and reads it back. Five successive pins fetch 15 packs in total. One final pin fetches five.

| Phase per trial | GET | PUT | 4 KiB GET / PUT bytes | 16 KiB GET / PUT bytes |
| --- | ---: | ---: | ---: | ---: |
| Publication for all policies | 5 | 10 | 21,000 / 21,160 | 82,440 / 82,600 |
| Extra with history off | 0 | 0 | 0 / 0 | 0 / 0 |
| Extra after every sync | 25 | 5 | 63,320 / 160 | 247,640 / 160 |
| Extra at end | 7 | 1 | 21,064 / 32 | 82,504 / 32 |

The loopback Moto meter counts object bodies at the HTTP boundary. The trial excludes setup, initial empty-head GET, reader verification and the separate race. In that check a conditional pin PUT paused at the server while a second revision published. Both the existing and in-flight pins still resolved to revision one, reassignment failed and the reader verified revision two at the live head.

## Reproduce

Use this benchmark with the engine at `ff9e879`, Blood 0.0.25 generic release builds, Python 3.12, Moto server 5.2.7 and boto3 1.45.8. Each trial uses a fresh ALOG/02 writer, mirror prefix and fixed synthetic writes. The policy order rotates. OS caches stay enabled. This measures the native layer and exporter with local Python transport and excludes GUI, mounts and WAN service latency.

```sh
export BLOOD_CPU=generic BLOOD_DAEMON=0 BLOOD_TOOLCHAIN=local
(cd labs/layer && blood build --release -o astra-layer)
(cd labs/layer_sync && blood build --release -o astra-pack)
python3 -IB tests/bench_history.py labs/layer/astra-layer labs/layer_sync/astra-pack
```
