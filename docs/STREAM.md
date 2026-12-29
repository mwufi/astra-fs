# Pinned range reader

By default, the [standalone Linux mount](../bridges/mount.py) starts one native `drift serve REV` process. Blood resolves the branch once, validates the tree and sends its commit ID and index over a private pipe. The same reader serves every cache miss until unmount. For standalone S3 access this also reuses one SDK worker and its connection pool. The [Mac R2 helper](R2-NATIVE.md) uses a private socket to its existing SDK session. Sealing a writable mount runs a separate conditional publication.

```sh
mkdir "$work/mnt"
python3 bridges/mount.py --bin ./drift --store "$DRIFT_STORE" \
    mount main "$work/mnt" --stats
# In another shell, after readers have closed their files
fusermount3 -u "$work/mnt"
```

## Cache ownership and controls

The released 0.7.2 adapter caches by path and frame position within one snapshot. The source tree at `b90a894` also supports content-based reuse, gateway sharing and the optional small-file request below. These changes keep the v1 object format and the ordinary `DRIFT/1` read request.

| Layer | Scope and behavior in this source revision |
| --- | --- |
| [Verified frames](../bridges/mount.py) | One private cache per standalone snapshot by default. A native [gateway origin](../bridges/cloud/origin.py) shares one cache across all its clients and pins, including after a reader closes. Each cache holds up to 512 frames (64 MiB of payload) and evicts the least recently used frame first. |
| Chunk offsets | Each snapshot builds cumulative offsets on demand and retains up to 64 arrays for binary search. The native reader still walks locators for a miss. |
| Native pack | A reader can retain one verified whole pack. `--prefetch-packs` enables fetching a shared pack up to 4 MiB on first use. A standalone large chunk still uses ranges. In either mode a whole pack from the [disk cache](CACHE.md) can occupy this slot, up to 16 MiB. |

Frames start at each chunk boundary and cover at most 128 KiB, including a shorter final frame. The cache key pairs the frame digest (SHA-256) from the pinned index with the exact frame length. A short chunk without a frame list uses its chunk digest. The adapter checks the length and digest of **every** slice in one native reply before sharing any of them, even if Blood verified a whole chunk. Only verified frames can be reused across paths and pins. A mismatch fails the read with `EIO`.

Cold reads on one snapshot serialize on its pipe. A fully warm read can finish during an unrelated miss. The adapter combines adjacent missing frames into native requests of at most 1 MiB, stopping at cached frames. The [Mac R2 helper](GATEWAY-RANGES.md#read-ahead-in-the-mac-r2-helper) can extend a miss synchronously toward the next MiB boundary or EOF. Standalone mounts and gateways leave this off. Pack prefetch is independent.

With read-ahead enabled, each snapshot tracks consecutive aligned 128 KiB reads for files at least 1 MiB long. The [scan history](../bridges/mount.py) covers the eight most recently used paths in that snapshot, even when verified frames are shared across pins. A fresh start at zero qualifies on the third page. A nonzero start or a seek on a tracked path qualifies on the fourth. Cache hits count toward the sequence without initiating a fetch. See the [interleaved scans and short seeks](benchmarks/scan-layout.md) for the resulting pack traffic.

### Standalone mount options

- `--prefetch-packs` can help dense reads of neighboring files and transfer unused bytes on sparse workloads. It is off by default.
- `--legacy-reader` runs separate commands to resolve a branch, load its index and read each uncached range. It excludes `--prefetch-packs` and requires no persistent reader.
- `--stats` writes native logical object counters to stderr on exit, including startup and reads. Publication and SDK retries are excluded. Sum the command records in legacy mode. A cache hit can still produce an HTTP response at the gateway.

## Pipe protocol v1

This is a local, single-client interface with no listener. All integers are unsigned 64-bit little-endian. Only one request may be outstanding. Use the native executable and bridge from the same revision.

| Direction | Bytes | Meaning |
| --- | --- | --- |
| Reader → client | 8 + 64 + 8 | ASCII `DRIFT/1` followed by LF, lowercase ASCII commit ID, index byte count |
| Reader → client | index byte count | JSON path-to-attributes object in sorted native row order, as emitted by `drift index` |
| Client → reader | 8 + 8 + 8 | Zero-based row in that index, byte offset, exact byte count |
| Reader → client | 8 + reported count | Verified byte count followed by raw bytes, or zero for a failed integrity check |

Use the emitted member order for row numbers, counting the root at zero, directories and symlinks included. Only request regular files. This avoids filename parsing in the request stream, including for names containing tabs, newlines or leading dashes. The bridge caps the startup index at 512 MiB and validates it before mounting.

Read requests must be entirely within the file, with a length between 1 byte and 1 MiB. The adapter handles EOF and zero-length reads locally and splits larger requests. Blood buffers one response until every covered range has passed verification. A zero reply fails the whole request with EIO. No unverified prefix is returned. A malformed request, interrupted input or store transport failure terminates the reader. Closing stdin at a request boundary shuts it down normally.

The bridge gives startup and each native exchange 120 seconds by default. A broken or stalled pipe fails the current operation and tears down the process group. The next uncached request opens the exact pinned commit again. This never follows a moved branch. Closing the mount releases the reader and its SDK worker before any seal attempt.

## Optional small-file request

Use a native build with `drift serve --batch-small -- REV` support (introduced in `640ac3e`). Check `drift --help` for the flag. The 0.7.2 release lacks it, and a later development binary may print the same version. The handshake carries no feature bits. Without explicit opt-in, the reserved row below is invalid and ends the session.

The [gateway](GATEWAY-RANGES.md#optional-small-file-batches) passes the flag when started with `--bin` and `--batch-small`. The standalone `bridges/mount.py mount` CLI does not expose it. Ordinary range requests remain valid on a batch-enabled pipe. Each request uses the same pinned index, even if the original branch moves.

| Direction | Fields (all integers are little-endian u64) |
| --- | --- |
| Client → reader | Reserved row `0xffffffffffffffff`, file count, total bytes, then one row number per file |
| Reader → client | Total byte count followed by the complete files concatenated in request order, or a single zero count on verification or planning failure |

Select 1–2,048 distinct regular-file rows. Each must contain exactly one chunk and 1–16,384 bytes. The declared total must equal the sum of the file sizes and fit within 1 MiB. Invalid counts, rows, file shapes, lengths or truncated requests terminate the session. The adapter handles short pipe writes under the same deadline as the response.

[Blood](../reader_small.blood) sorts physical spans by pack and offset, combines adjacent or overlapping spans and skips unrequested gaps. The reader rejects a plan with more than 64 runs before any pack GET. A failed digest or excess fragmentation yields a zero count and leaves the reader available. The batch bypasses the adapter's frame cache. The native reader can reuse a verified whole pack or retain one when the batch covers it completely. Even with `--prefetch-packs`, a partial batch does not expand to a whole-pack fetch.

## Offline checks

Use a matching binary and checkout. These tests need no kernel mount.

```sh
export DRIFT_BIN="$PWD/drift"
python3 -IB tests/test_stream.py
python3 -IB tests/test_bench_reuse_frames.py
python3 -IB tests/test_reader_small.py
python3 -IB tests/test_gateway_small.py
python3 -IB tests/test_pinned_preload.py
```
