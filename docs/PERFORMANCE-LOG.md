# Durable local publication in one log flush

For a long-lived local writer, the [Blood log](../labs/durablelog/log.blood) cut **eight sync calls to one** per publication. With all v1 prefix directories present on Linux, median publication time fell from 6.51 to 1.39 ms and p99 from 51.73 to 13.05 ms. The log grew 1.53% more than v1 and took 130–133 ms to reopen. Replaying on every CLI invocation would erase the gain.

The experiment leaves production code and v1 storage unchanged. Keep it isolated until a checkpoint can bound replay and power-interruption tests can verify durability.

## Paired results

Each edit replaces 4 KiB in a 64 MiB image. The table shows milliseconds for the **publication step only**, using nearest-rank percentiles across three runs of 128 edits including outliers. “On demand” starts with the directories created by the seed. “Provisioned” starts with all 256 two-digit prefixes for each immutable namespace.

| Platform | Prefixes | Store | p50 | p95 | p99 | Maximum |
|---|---|---|---:|---:|---:|---:|
| Linux x86-64 | On demand | v1 | 5.26 | 20.14 | 27.49 | 52.09 |
| Linux x86-64 | On demand | Log | 0.77 | 2.77 | 4.91 | 6.08 |
| Linux x86-64 | Provisioned | v1 | 6.51 | 42.85 | 51.73 | 205.68 |
| Linux x86-64 | Provisioned | Log | 1.39 | 5.99 | 13.05 | 74.03 |
| macOS arm64 | On demand | v1 | 74.99 | 150.75 | 199.35 | 329.60 |
| macOS arm64 | On demand | Log | 7.89 | 15.74 | 19.56 | 29.52 |
| macOS arm64 | Provisioned | v1 | 57.96 | 123.96 | 164.68 | 1,328.22 |
| macOS arm64 | Provisioned | Log | 6.70 | 15.83 | 24.15 | 30.22 |

Separate Linux `strace` runs showed one log sync for every edit in both configurations. v1 issued eight syncs for every provisioned edit and eight to eleven with on-demand directories. The [measurements](../labs/durablelog/measurements.json) include the histograms.

**Compare stores within a pair.** The shared Boat VM (Linux 7.0.0-44, ext4) and Mac (macOS 27.3.1) showed substantial timing variation. In the three provisioned Linux runs the v1 medians were 2.53, 35.00 and 5.66 ms. Corresponding log medians were 0.91, 4.85 and 1.11 ms. The log finished first in 376 of 384 pairs. An earlier on-demand Linux pilot measured 30.77 and 4.01 ms medians respectively. The final runs also synchronized the test roots before setup and verified all source history. Changes in load confound comparisons across configurations.

The data file includes all 1,536 final pairs and pilot summaries. Each trial’s nanosecond arrays and the shared fixture’s byte arrays follow edit order. The first edit reverses `seed.log_first` and subsequent edits alternate.

## Bytes and restart costs

The 128 edits change 524,288 logical bytes. The prototype keeps the existing pack and page granularity, so **write amplification remains high**. The numbers below count file contents issued and retained after the seed. They exclude directory blocks, filesystem journals, allocation rounding and device traffic. v1 rewrites a 64-byte ref per edit. The log adds 411 bytes of framing per three-record batch and pads to a 4 KiB boundary. Its issued bytes equal its growth.

| Platform | Prefixes | v1 issued | v1 growth | Log issued and growth |
|---|---|---:|---:|---:|
| Linux | On demand | 19,941,960 | 19,933,768 | 20,238,336 |
| Linux | Provisioned | 19,941,942 | 19,933,750 | 20,238,336 |
| macOS | On demand | 19,941,915 | 19,933,723 | 20,238,336 |
| macOS | Provisioned | 19,941,963 | 19,933,771 | 20,238,336 |

Each final log occupied 87,375,872 bytes including the signature and seed. Creating and syncing an empty log took 0.45–3.39 ms on Linux and 5.49–13.69 ms on macOS. Large writes can favor v1. For the provisioned Linux seed the median was 159.58 ms in v1 and 212.49 ms in the log.

Reopening immediately after each run, without dropping caches, took **129.69–148.71 ms on Linux and 81.80–103.27 ms on macOS** for a full validating log scan and flush. The v1 reconnect and ref lookup took 0.008–0.016 ms and 0.035–0.054 ms respectively. The v1 read performs less work because the store already has individually addressable objects. Historical byte comparisons were outside both reopen timers.

## What was measured

[The driver](../labs/durablelog/bench.blood.in) measures publication by an open, single writer on a local filesystem. It compiles the repository's [unchanged v1 store](../store/store.blood) and the lab in a temporary Blood workspace. The production package has no dependency on the lab. The log itself is the prototype's durable backing store. It has no asynchronous v1 writes to finish.

* [The fixture](../labs/durablelog/fixture.py) uses native `drift push` on one deterministic 64 MiB image, then 128 native `patch` calls, each replacing 4,096 bytes at successive 512 KiB intervals. It checks the native PUT counters, runs `verify main --history` and compares a fresh checkout to the expected image. Native timestamps and nonces vary.
* Each timed pair receives the **same** in-memory pack, compressed page, commit and expected head from that trace. A new store receives the full seed first. Each edit has its own acknowledgment. There is no batching across edits. The driver alternates which store goes first and reverses the starting order every other run. Every trial reopens both stores and checks the final head and every historical object against the source.
* v1 times three native `store.put` calls and `store.cas`. Each immutable write stages a file, flushes with `.Stable`, links and syncs the directory. CAS locks the store, rereads the ref and durably replaces it. Creating a new prefix syncs its parent too.
* The log times length and CAS checks, framing, SHA-256 verification, checksum, padding, positional write, **one `.Stable` file sync** and index update. The session holds an exclusive file lock from before replay through close. Both sides use Blood 0.0.25's stable sync mode. On Linux this calls `fsync`. On macOS the runtime requests `F_FULLFSYNC`. Only Linux calls were traced.
* Times exclude fixture generation and loading, process startup, session setup, seed, reopen, history verification, FUSE, application journaling and filesystem-wide `syncfs`. The log never publishes a v1 directory or remote ref. Any requirement to do that before acknowledgment changes the cost. These numbers cannot be subtracted from a mounted save or compared directly with LSVD.

## Recovery contract

The log checks canonical names and content digests for opaque v1 objects on one branch, `main`. The caller is responsible for valid commit JSON, tree reachability and page-to-pack links.

* A new `main.wal` starts with a 4 KiB signature block. The caller supplies an existing, durably provisioned private directory with stable paths. Opening requires an exclusive nonblocking lock on a private regular file with one hard link. Opening and creating both flush the file and sync its directory before returning. Reopening stabilizes complete writes that survived an interrupted acknowledgment.
* A batch has a 160-byte header with magic, little-endian 64-bit total size, record count and start offset, previous batch checksum, expected head and header checksum. The initial expected head uses 64 zero bytes. Each record has a one-byte kind, little-endian 64-bit length, 64 ASCII hex digest bytes and the object bytes. Exactly one commit comes last. Its digest is the next head. Zero padding and a 32-byte SHA-256 over all preceding batch bytes complete the frame. Each starts on a fresh 4 KiB boundary. Batches are capped at 4,096 records and 128 MiB including overhead.
* The writer compares repeated keys byte for byte, keeps original immutable spans, writes the entire batch, flushes, then changes the visible in-memory index. There is no separate ref write. Readback rehashes objects. A stale CAS fails before writing. A write or sync error disables that handle. An unacknowledged complete batch can survive. Check the previous receipt and recovered head before retrying.
* [Recovery](../labs/durablelog/recovery.blood) rechecks the header before trusting lengths, the checksum chain, offsets, expected heads, object digests and final commit. A recognizable incomplete suffix exposes only the verified prefix and blocks writes. Repair requires the exact receipt of that prefix, truncates the suffix and flushes. A complete damaged frame stops recovery. The scanner never skips ahead or silently truncates corruption.
* A receipt is the end offset and final batch checksum. An independently retained receipt lets replay require a previously acknowledged prefix, including when a later head repeats. With no receipt, a clean cut at a batch boundary is indistinguishable from an earlier valid history. The prototype does not persist a separate watermark. Any cost to persist receipts externally is outside the benchmark. Checksums detect accidental corruption. They cannot authenticate a writer.

### Failure evidence and limits

Both hosts passed `blood check`, 44 native root tests, eight native lab tests and release builds. The Mac also passed the eight lab tests with AddressSanitizer and nine existing native patch integration tests.

[Native tests](../labs/durablelog/log_tests.blood) physically shortened a two-batch file at every cut through the final 4 KiB batch. They also flipped one bit at each byte of an interior batch before a valid successor, recomputed outer checksums on malformed records and checked writer exclusion, CAS, immutable reuse, damaged reads, repair and same-head rollback.

[Black-box tests](../labs/durablelog/faults.py) capped the child process's file size at 5,000 bytes. Both platforms left a 904-byte partial append, returned no success, refused the next write and recovered after explicit repair. On Linux, `strace` separately injected EIO into the publication flush and killed the process at its reply write after a successful flush. Neither returned an acknowledgment. Both reopened with the complete batch, and stale retries left the file unchanged.

The injected EIO skipped a syscall with bytes still in cache. It cannot model a real device writeback failure. Treat such failures as requiring storage diagnosis and recovery from verified data. No power was cut. Alignment limits overwriting previous blocks but cannot guarantee atomic media writes, ordered hardware caches or VM persistence. A torn sector that damages a complete frame can make recovery fail closed. Replay scans all bytes. The index retains all unique keys. There is no compaction or retention policy.

## Reproduce

Use Python 3.10 or later with the pinned local compiler on PATH. Run from the repository root on the filesystem you want to test.

```sh
set -eu
umask 077
TMPDIR="$(mktemp -d)"
export TMPDIR
export BLOOD_HOME="$TMPDIR/home" BLOOD_CACHE_DIR="$TMPDIR/cache"
export BLOOD_TOOLCHAIN=local BLOOD_CPU=generic BLOOD_DAEMON=0
mkdir -p "$BLOOD_HOME" "$BLOOD_CACHE_DIR"
blood check
blood test --release --engine native
blood build --release -o "$TMPDIR/drift"
cd labs/durablelog
blood check
blood test --release --engine native
blood build --release -o "$TMPDIR/durablelog"
python3 -B faults.py "$TMPDIR/durablelog"
python3 -B bench.py --drift "$TMPDIR/drift" --raw "$TMPDIR/fresh.json"
python3 -B bench.py --drift "$TMPDIR/drift" --provisioned --raw "$TMPDIR/provisioned.json"
```

On Linux with `strace`, add `--inject` to the fault command and `--trace` to each benchmark. Tracing runs an extra untimed trial. The benchmark defaults to three trials of 128 edits. The raw files include nanoseconds for setup, seed, each paired publication and reopen. The [diagnostic CLI](../labs/durablelog/main.blood) can also inspect a disposable log. Each invocation reopens the file, so command latency includes full replay.

```text
init DIR
inspect DIR [RECEIPT]
append DIR RECEIPT BASE|- SOURCE KEY...
get DIR KEY
repair DIR RECEIPT
```

Use a trusted local v1 fixture as SOURCE, canonical immutable keys in publication order and `-` for an absent base. Append requires the current receipt and the expected head. Inspect accepts an earlier receipt to check for loss across an uncertain outcome. Before repairing, compare with the last independently acknowledged receipt and preserve a copy of the original file.
