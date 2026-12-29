# APACK01 reader catch-up on Apple Silicon

**Keep the trusted receipt with each reader.** At 128 published edits, a reader one edit behind needed 2 GETs and 4,232 bytes. Starting from the same immutable base with no local log needed 129 GETs and 537,632 bytes. Staging a replacement image used about 125 times the cold replay traffic for similar loopback latency.

## Measured work

Medians of three runs per case on macOS arm64, in milliseconds. CPU includes the Python driver, loopback Moto server and native children. Native CPU is the child portion. Bytes count response bodies including the 32-byte head. [Machine-readable measurements](replay-cost.json) include the emulator versions.

| Published edits | Reader | GETs | Bytes | Wall ms | CPU ms | Native CPU ms |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Cold | 2 | 4,232 | 103.0 | 49.6 | 37.1 |
| 1 | One behind | 2 | 4,232 | 71.0 | 48.2 | 35.9 |
| 1 | Current | 1 | 32 | 57.3 | 48.0 | 36.8 |
| 32 | Cold | 33 | 134,432 | 121.8 | 100.3 | 37.5 |
| 32 | One behind | 2 | 4,232 | 82.6 | 52.2 | 37.5 |
| 32 | Current | 1 | 32 | 61.3 | 50.7 | 37.5 |
| 128 | Cold | 129 | 537,632 | 254.5 | 234.6 | 38.3 |
| 128 | One behind | 2 | 4,232 | 74.4 | 49.5 | 36.7 |
| 128 | Current | 1 | 32 | 60.3 | 48.9 | 36.2 |
| 128 | Full image | 2 | 67,108,896 | 260.3 | 132.9 | 0.0 |

Each pack contains one synthetic 4 KiB overwrite. Cold peers already have the 64 MiB base. Three persistent peers advance to sequences 0, 31 and 127 before each timed catch-up. The current check repeats the resulting receipt and must leave the WAL byte-identical. `safe_replay.receive` opens the native layer, verifies the log and seal and fingerprints the entire base even when current. This explains the substantial fixed CPU cost.

The full-image control reads the same head and downloads one prebuilt image at sequence 128. It checks a trusted SHA-256 while streaming to private scratch and syncs the file. It excludes production, upload, installation and reader switching. A real generation transition requires those steps. Three loopback observations cannot establish a precise latency crossover.

## Current receipt with a validated fingerprint cache

At 128 edits, the fingerprint command took 37.9 ms of a 57.5 ms full check in a separate run. Reusing the fingerprint reduced the whole check to 26.2 ms and CPU from 46.9 to 14.5 ms. The 68.6 ms first fill includes a full hash and a durable record. Reuse recovered that cost on the second check here.

Each row gives median milliseconds over seven checks on one reader. The fingerprint interval includes process startup, inventory checks and exit. A hit skips hashing 64 MiB of file contents. It retains the inventory checks. Every mode fetched the same 32-byte head once, reopened the native layer, verified its WAL and returned the same receipt without changing a WAL byte.

| Edits | Mode | Wall | CPU | Native CPU | Fingerprint wall | Fingerprint CPU |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Full | 55.4 | 43.8 | 35.3 | 35.5 | 33.0 |
| 1 | Fill | 69.7 | 43.4 | 35.5 | 51.7 | 33.5 |
| 1 | Hit | 22.7 | 12.1 | 4.2 | 4.5 | 2.1 |
| 32 | Full | 60.2 | 46.3 | 35.9 | 37.4 | 33.6 |
| 32 | Fill | 65.6 | 46.2 | 36.1 | 48.2 | 33.8 |
| 32 | Hit | 26.4 | 15.0 | 4.7 | 5.6 | 2.3 |
| 128 | Full | 57.5 | 46.9 | 36.2 | 37.9 | 33.9 |
| 128 | Fill | 68.6 | 46.7 | 36.0 | 46.4 | 33.2 |
| 128 | Hit | 26.2 | 14.5 | 4.5 | 5.6 | 2.0 |

Use `safe_replay.receive(..., fingerprint_cache=directory)` only with a dedicated, trusted 0700 directory outside the layer on the same local filesystem. The default still hashes every file. Reuse assumes immutable base files, stable identities, reliable change times and trusted cache contents. Leave it disabled for metadata rollback or silent corruption checks. See the [native cache contract](../../labs/layer_sync/pack.md#reusing-a-base-fingerprint).

Add `--compare-current` to the command below for this separate measurement. It reuses one reader, creates an empty cache directory for each fill, then alternates the order of full checks and hits. It checks the record's digest, inode and change time and omits the full-image download.

## When does compaction pay?

Base the decision on how many packs each reader is **missing**. Each APACK01 here is 4,200 bytes. The shared head cancels out. With byte cost alone a 64 MiB image becomes smaller at 15,979 missing packs. At 128 missing packs, staging that image saves 127 GETs but transfers 66,571,264 additional bytes.

For serial GETs, let `L` be round-trip seconds and `B` bytes per second. A single image wins on modeled transfer time when `missing × (L + 4200/B) > L + 67108864/B`. At 10 MiB/s and 80 ms this first happens at 81 packs. At 40 ms it takes 160. These are illustrative network assumptions. For cost, compare saved requests times cost per GET with added bytes times cost per byte. Compact only when aggregate reader savings cover creating, verifying, publishing and retaining the new generation, or before a capacity limit would prevent safe replay.

A compacted base needs its own verified generation. Bind its file sizes and fingerprint to the exact source head, publish immutable objects first and conditionally switch only if the source is still current. Stage and verify on a fresh peer before switching readers. Preserve old objects and bases for pins and lagging peers. Keep receipts bound to the local WAL seal, revision and base. Reconcile uncertain syncs or lost receipts before advancing. Respect the 65,536-edit bound and both 128 MiB limits for encoded packs and the local WAL, including framing. This experiment never replaces a base or removes history.

## Reproduce

Use source `700ecd6`, Blood 0.0.25 native release binaries, Python 3.12, boto3 1.45.8 and Moto server 5.2.7. The sender uses the native cached exporter and trusted `Mirror`. Setup, publication and full-file checks through independent native readers are untimed. OS caches remain enabled.

```sh
python3 -IB tests/bench_replay.py /path/to/astra-layer /path/to/astra-pack
```
