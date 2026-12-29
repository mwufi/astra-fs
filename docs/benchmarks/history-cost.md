# Optional history and fingerprint caching on Apple Silicon

**With history off, the cache cut the five-export median from 182.6 to 70.6 ms for 4 KiB writes and from 183.4 to 63.4 ms for 16 KiB writes.** Both cached totals include the first durable fill. That first export cost more. Later exports took 4.7–5.5 ms with reuse across all policies. The APACK01 bytes and object counts matched across cache modes.

## Five synced writes per trial

All timings are wall milliseconds. Each cell is the median of three trial sums, except the first and later export columns. Those report the median of three first exports and twelve subsequent exports respectively. Phase medians need not sum to the total. [Trial totals, pin latency by sequence and stage counts](history-cost.jsonl) show the variation.

| Write | Pins | Fingerprint | WRIT + SYNC | First export | Later export | All exports | Validate | Publish | Pin | Total |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 KiB | off | full | 22.0 | 36.6 | 36.3 | 182.6 | 0.5 | 39.0 | 0.0 | 244.3 |
| 4 KiB | off | cached | 20.3 | 45.5 | 5.5 | 70.6 | 0.4 | 43.7 | 0.0 | 136.9 |
| 4 KiB | every | full | 22.2 | 36.7 | 37.0 | 185.6 | 0.5 | 35.9 | 50.5 | 288.9 |
| 4 KiB | every | cached | 19.8 | 46.2 | 5.2 | 66.7 | 0.4 | 37.3 | 52.6 | 171.8 |
| 4 KiB | end | full | 24.1 | 37.2 | 37.1 | 185.8 | 0.5 | 42.2 | 12.7 | 263.7 |
| 4 KiB | end | cached | 21.7 | 46.4 | 5.2 | 66.3 | 0.5 | 39.4 | 9.7 | 150.2 |
| 16 KiB | off | full | 19.9 | 35.9 | 36.5 | 183.4 | 0.5 | 36.7 | 0.0 | 238.6 |
| 16 KiB | off | cached | 20.5 | 44.5 | 4.8 | 63.4 | 0.4 | 30.5 | 0.0 | 116.1 |
| 16 KiB | every | full | 23.0 | 35.5 | 36.1 | 182.8 | 0.6 | 32.3 | 38.3 | 274.1 |
| 16 KiB | every | cached | 22.8 | 45.5 | 5.1 | 65.6 | 0.5 | 35.2 | 42.0 | 169.4 |
| 16 KiB | end | full | 25.5 | 36.5 | 36.0 | 179.5 | 0.6 | 32.6 | 12.2 | 250.3 |
| 16 KiB | end | cached | 20.4 | 43.0 | 4.7 | 61.7 | 0.4 | 29.4 | 8.8 | 121.7 |

Each new writer started with a 40-byte ALOG/02 WAL. By default every export hashes the entire 64 MiB base, including an untouched 32 MiB file. Each cached trial started empty. The first export wrote and synced a 104-byte record. The next four checked the inventory and reused it. The benchmark checks the record digest, inode and change time. Both modes start a process and validate the whole WAL on every export. Cache reuse assumes [trusted private storage and immutable files](../../labs/layer_sync/pack.md#reusing-a-base-fingerprint).

## Work per trial

Local byte totals describe logical inputs and outputs. Base hash volume follows from the validated record generations and exporter code. Physical disk traffic and OS cache behavior were unmeasured.

| Stage | Operations | 4 KiB writes | 16 KiB writes |
| --- | --- | ---: | ---: |
| Write and sync | 5 writes, 5 barriers | 20,480 payload bytes | 81,920 payload bytes |
| WAL growth | 5 batches | 21,200 bytes | 82,640 bytes |
| WAL snapshots | 5 exports | 63,800 bytes | 248,120 bytes |
| Base hashing, full / cached | 5 / 1 scans of file contents | 320 / 64 MiB | 320 / 64 MiB |
| Pack output and validation | 5 packs, 5 checks | 21,000 bytes | 82,440 bytes |

| Object phase | Calls | GET / PUT | 4 KiB GET / PUT bytes | 16 KiB GET / PUT bytes |
| --- | ---: | ---: | ---: | ---: |
| Publish in every policy | 5 | 5 / 10 | 21,000 / 21,160 | 82,440 / 82,600 |
| Extra with pins off | 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| Extra after every sync | 5 | 25 / 5 | 63,320 / 160 | 247,640 / 160 |
| Extra once at end | 1 | 7 / 1 | 21,064 / 32 | 82,504 / 32 |

Each pin reads the head and full chain, conditionally creates a name and verifies it by reading it back. Five pins fetch 15 packs. One final pin fetches five. In a separate race, a pin PUT paused at the server while a newer revision published. The existing pin and the in-flight pin both retained the original edits, reassignment failed and a fresh reader verified the newer head.

## Reproduce

Use the benchmark with `ff9e879` plus trusted publisher `b759f17`, native layer `3ead35c` and `f0863e5`, and exporter `8b54e79`. The writer supplies a trusted base fingerprint and verified file sizes to `Mirror`. This run used macOS arm64, Blood 0.0.25, Python 3.12.8, Moto server 5.2.7 and boto3 1.45.8. The synthetic loopback test rotates policy order and alternates cached and uncached runs. Only object bodies count at the HTTP boundary. Setup, the initial empty-head GET, verification by a separate reader and the race are outside the measured phases. Results exclude GUI, mount and WAN latency.

```sh
export BLOOD_CPU=generic BLOOD_DAEMON=0 BLOOD_TOOLCHAIN=local
(cd labs/layer && blood build --release -o astra-layer)
(cd labs/layer_sync && blood build --release -o astra-pack)
python3 -IB tests/bench_history.py labs/layer/astra-layer labs/layer_sync/astra-pack --compare-cache
```
