# Astra range layer

This opt-in Blood package overlays byte ranges on immutable local files. The daemon uses only its own WAL, an initialization marker and the base directory. The root package and its v1 store are unchanged. Use disposable, trusted, durably provisioned roots with a single cooperating writer and stable paths.

See [pipelined registration](registration.md) for the opt-in startup path and its multi-file measurements.

## Protocol v1

Run `astra-layer ROOT` for the writer or `astra-layer ROOT --read-only` for a snapshot taken at open. Place immutable regular files in `ROOT/base/` under decimal IDs 1 to 1,000,000. The directory and file names must remain stable. File sizes stay fixed. There is no discovery handshake.

Requests on stdin are exactly 24 bytes, little-endian `<4sIQQ>` (operation, ID, byte offset, length), followed by the declared bytes only for WRIT. Replies on stdout are `<IQ>` (Linux errno, payload size), followed by that many bytes. Zero status means success. Only READ and STAT return data. The limit is 4 MiB per request.

| Operation | Effect |
|---|---|
| READ | Return available bytes through EOF. A read past EOF is empty. |
| WRIT | Replace an in-bounds range in memory. Subsequent reads by this writer include it. |
| STAT | Use zero offset and length. Return the file length as a little-endian u64. |
| SYNC | Use all zero numeric fields. Stabilize the complete pending batch across all IDs. |
| STOP | Same fields and barrier as SYNC. Reply before exit. |

A read-only session rejects WRIT with EROFS. Its SYNC is a no-op. Start a new observer after a successful SYNC to see the new state. EOF can discard unsynced edits. A failed dirty barrier returns EIO when possible and terminates the writer. Inspect the root before retrying an uncertain commit.

## Publication and recovery

* A writer holds a nonblocking exclusive root lock. A separate WAL lock serializes publication against opening a snapshot. Existing readers use their own verified copy. Opening pins the base directory and uses no-follow relative lookups. A gap in the overlay checks the directory name and verifies the opened file's metadata before and after reading. A covered read uses only memory.
* Staging records the file identity and exact bytes in a resident buffer. A hash map keyed by inode and 4 KiB page points to ordered, disjoint live ranges in that buffer. New ranges clip or replace earlier ones. The page size affects indexing only. Reads seek by binary search and copy intersecting pieces. One gap triggers a read of the remaining base suffix followed by overlay copies. Changing a fragmented interval can rebuild that page's vector, bounded by 4,096 pieces.
* A 40-byte `layer.wal` header holds `ALOG/02\n` and the expected final SHA-256 digest. Each batch adds a 64-byte header with magic, start, size, count and previous digest. Each record adds 48 bytes for ID, payload length, offset, file length, device, inode and ctime in nanoseconds. The final 32 bytes hash the batch header and records. Replay verifies lengths, identities, chain and final digest. A cut exactly between batches also fails if the expected tip remains.
* A dirty barrier checks the marker, WAL path and descriptor, base directory identity and **every edited file**. It appends one batch, overwrites the 32-byte tip and requests one stable file flush. The named log must still match the descriptor afterward. A clean barrier checks the marker and WAL stamps without flushing. Linux tracing confirmed two positional writes and one fsync for a successful dirty barrier. A covered 4 KiB update needed no base pread.
* The 40-byte `layer.init` binds the base directory and WAL device and inode numbers. The first writer stabilizes the log, stages and flushes the marker, renames it and syncs the directory. Later writers also stabilize the WAL and directory on open. A missing WAL with a marker fails closed. Readers leave pristine roots untouched. Checked markerless logs from `78198a5` onward are readable and get a marker after successful writer replay. Use a new root for the older `385994e` format.
* The log, including pending data and framing, is capped at 128 MiB and 65,536 records. Further nonempty writes return ENOSPC. There is no checkpoint or compaction. Startup verifies the full log. Memory also includes the index, base identities observed in this session and I/O buffers.

These checks assume a private local filesystem. They detect common accidental corruption and replacement. Identical timestamps can hide live same-size mutations. Checksums do not authenticate the writer. Losing both marker and log looks like a new root. Restoring an older intact log and tip into the same inode can roll back history. A torn append, tip or initial WAL can require manual recovery. A complete unacknowledged batch can survive. No power was cut and no device writeback failure was simulated. These tests exercise process death, syscall failures and warm filesystem caches.

## Measured CPU

[Samples](results.json) compare `78198a5` (linear lookup) and `8144ed9` (indexed and guarded). Each pair opened **the same 51,908,888-byte WAL** on a 64 MiB image after 12,288 scattered 4 KiB edits, one hot page and 12,288 overlapping 32-byte updates on it. Each workload ran six pairs in alternating order. Each observation started a new reader and checked every byte returned. The values are mean child user plus system CPU in ms, including process startup, replay, STAT and STOP. Client CPU is excluded.

| Observer workload | Linux old | Linux new | Mac old | Mac new |
|---|---:|---:|---:|---:|
| Replay only | 80.78 | 66.29 | 56.14 | 40.49 |
| 4,096 reads, half untouched | 317.38 | 90.90 | 263.95 | 93.64 |
| 4,096 earlier hits | 256.25 | 102.90 | 201.47 | 63.20 |
| 4,096 hot and crossing reads | 311.13 | 95.34 | 299.43 | 78.29 |

**A regression caught by saturation testing.** The first index in `6338a44` rebuilt a vector on every byte replacement. Filling one page byte by byte and rewriting it randomly to the 65,536 record cap gave the following mean CPU times over two runs in reverse order. The next write had to return ENOSPC, followed by exact readback and STOP. The final index replaces exact matches in place. Its writer still used slightly more CPU than the linear version.

| Host and operation | Linear | First index | Final |
|---|---:|---:|---:|
| Linux writer ms | 124.80 | 724.36 | 125.89 |
| Linux reopen and read ms | 47.68 | 538.10 | 10.57 |
| Mac writer ms | 161.77 | 607.86 | 169.13 |
| Mac reopen and read ms | 50.14 | 328.70 | 6.09 |

## Metadata cost

A separate test allocated the same 1,000 files, staged 1,000 distinct 4 KiB pages in one file or across 1,000 files, then synced once. Each of six balanced pairs followed with 64 separately synced 4 KiB replacements on file 1. Both arms ended with 4,415,496 WAL bytes and a new observer verified all files. The table pools 384 SYNC round trips per arm, excluding the preceding WRIT. Median writer CPU includes seeding and STOP.

| Host | Edited files | p50 ms | p95 ms | p99 ms | Writer CPU ms |
|---|---:|---:|---:|---:|---:|
| Linux | 1 | 0.29 | 0.44 | 0.71 | 16.73 |
| Linux | 1,000 | 0.80 | 1.34 | 2.12 | 49.19 |
| Mac | 1 | 4.35 | 7.39 | 9.83 | 25.92 |
| Mac | 1,000 | 6.00 | 11.98 | 16.96 | 132.03 |

Linux tracing counted one leaf stat per WRIT. Each dirty SYNC added four WAL stats, a marker stat, a base-directory stat and one relative stat per edited inode. This last cost grows linearly to the record limit. Checking only pending IDs would miss a changed earlier file. The 128 covered reads issued zero filesystem calls on base or log after open. The 128 untouched reads of that same edited file issued 128 directory stats, 128 opens, 256 file stats and 128 preads.

## Direct durable write latency

The 64 MiB fixture received 128 replacements at a 512 KiB stride. Times in ms start before the first WRIT of the group and end at the SYNC reply. Single-edit values use nearest ranks across 384 groups. The final column lists the three observations with all 128 writes sharing one barrier. A fresh observer checked the whole image after each trial. Startup, fixture creation, readback, FUSE and filesystem-wide syncfs are outside these timers.

| Host | Edit | p50 | p95 | p99 | Max | All 128 in one group |
|---|---:|---:|---:|---:|---:|---|
| Linux | 4 KiB | 0.28 | 1.24 | 2.72 | 3.26 | 3.68, 14.02, 4.12 |
| Linux | 16 KiB | 0.35 | 1.96 | 3.44 | 5.70 | 6.19, 4.99, 8.96 |
| Mac | 4 KiB | 5.22 | 11.36 | 41.59 | 459.85 | 7.71, 22.86, 10.16 |
| Mac | 16 KiB | 5.09 | 11.26 | 25.95 | 52.85 | 8.06, 37.32, 10.58 |

The 4 KiB runs grew by 542,720 bytes with individual barriers or 530,528 bytes batched. The 16 KiB runs grew by 2,115,584 or 2,103,392 bytes. Add 32 issued bytes per barrier for the overwritten tip. These totals exclude the initial 80 bytes, allocation rounding, journals and device traffic. The shared Linux VM and Mac both varied substantially under load. Earlier Linux runs on `339a0f7` measured 0.88 and 2.52 ms median SYNC in the one and 1,000 file arms. Compare arms within a run. Direct pipe timings cannot establish mounted-filesystem performance.

## Reproduce

Use Blood 0.0.25 with the local generic native toolchain and Python 3.10 or later. Start at the repository root. To compare versions, build the same package at the named historical pins in separate disposable directories. All fixtures and logs are temporary.

```sh
set -eu
umask 077
TMPDIR="$(mktemp -d)"
export TMPDIR
export BLOOD_HOME="$TMPDIR/home" BLOOD_CACHE_DIR="$TMPDIR/cache"
export BLOOD_TOOLCHAIN=local BLOOD_CPU=generic BLOOD_DAEMON=0
mkdir -p "$BLOOD_HOME" "$BLOOD_CACHE_DIR"
for pin in 78198a5 6338a44; do
    mkdir "$TMPDIR/$pin"
    git archive "$pin" labs/layer | tar xf - -C "$TMPDIR/$pin"
    (cd "$TMPDIR/$pin/labs/layer" && blood build --release -o "$TMPDIR/$pin/bin")
done
cd labs/layer
blood check
blood lint
blood test --release --engine native
blood test --asan --engine native
bin="$TMPDIR/astra-layer"
blood build --release -o "$bin"
python3 -IB test_layer.py "$bin"
python3 -IB bench_metadata.py "$bin"
python3 -IB bench_lookup.py "$TMPDIR/78198a5/bin" "$TMPDIR/6338a44/bin" "$bin" --saturated
for trial in 1 2 3; do
    python3 -IB bench_lookup.py "$TMPDIR/78198a5/bin" "$bin"
    python3 -IB bench.py "$bin"
done
```

On Linux with strace, run `python3 -IB test_faults.py "$bin"` and `python3 -IB trace_metadata.py "$bin"`. The fault tests skip each positional write and the publication flush in turn with injected EIO, and interrupt marker installation with EIO and SIGKILL. A skipped append leaves the previous state. A skipped tip write refuses replay. A skipped flush can expose a complete cached batch despite a reported failure. Each marker interruption preserved the previous log and allowed a retry.

Both hosts passed three native lab tests in release and ASan, protocol tests and 44 root tests. The independent `7fbc7de` fault suite with client `ec4941d` passed 14 of 16 in strict mode. Its two failures assume the earlier eight-byte empty log and acceptance of a whole-batch cut. A disposable copy using `b"ALOG/02\n" + bytes(32)` for the empty log and `self.refuse(good[:cut])` for that cut passed all 16 on both hosts. No changes were made to those external test or client paths.
