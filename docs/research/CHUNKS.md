# Sparse reads and edits for large binary assets

**Keep the v1 chunk boundaries. Plan reads in verified frames and record writes as changed byte ranges.** A Blender task might open a scene, inspect one texture and skip thousands of sibling assets. An agent reading a header needs fewer bytes still. If the application scans or rewrites the entire scene, measure that separately. Storage chunking cannot infer which bytes describe a mesh.

## What an agent can do in 0.4.0

| Need | Existing interface | Transfer behavior |
| --- | --- | --- |
| Offline copy of a scene and known dependencies | `checkout REV DIR --only PATH` with repeated paths | Materializes each selected file completely. [Path prefetch](../../README.md) warms entire packs. |
| Inspect a binary header | `cat REV PATH --offset 0 --length 4096` | Streams verified ranges. Check exit status before using the result because a later range can fail. |
| Run an ordinary application | [Mount a pinned snapshot](../STREAM.md) | Loads the index up front and file data on demand. The reader verifies a complete response of up to 1 MiB before returning it. |

Keep unfetched bytes behind a range reader. A [hole in an ordinary file reads as zeros](https://man7.org/linux/man-pages/man2/lseek.2.html), which could silently corrupt an asset. A missing required range must fail the read.

### Evidence from the Boat lab

The [0.3.0 measurements](../RESULTS.md) used generated data at `c657f0d`. The [gateway trials](../benchmarks/gateway-mounted.json) report medians over three fresh mounts, including metadata and excluding SDK retries. They used a loopback S3-compatible service.

| Workload | Default ranges | Pack prefetch |
| --- | ---: | ---: |
| Three 64-byte probes in a 3 MiB asset | 7 GETs, 456,584 bytes, 216 ms | 4 GETs, 3,147,225 bytes, 267 ms |
| Compile and check 49 files | 52 GETs, 200,643 bytes, 498 ms | 4 GETs, 200,643 bytes, 283 ms |

Prefetch saved three requests at 6.9× the bytes for sparse probes. For the compiler it removed 48 requests at equal bytes. In a [separate local test](../benchmarks/boat.json), replacing a 512 MiB file after a 4 KiB edit wrote 2,393,510 bytes but read 534,852,624 origin bytes. Upload deduplication alone leaves almost a full file of reads.

## Designs worth adopting

| System | Mechanism | Implication for Astra |
| --- | --- | --- |
| Hugging Face Xet | [Content-defined chunks](https://huggingface.co/docs/xet/en/chunking) target 64 KiB with 8–128 KiB limits. [Reconstruction](https://huggingface.co/docs/xet/en/file-reconstruction) orders runs from larger objects called xorbs, combines neighboring reads and trims boundary bytes. | Preserve contiguous runs when choosing between duplicate locations. Track GETs per reconstructed MiB alongside bytes saved. |
| Object stores | [Xet CAS v2](https://huggingface.co/docs/xet/api) can aggregate disjoint ranges in a URL. [S3 GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) accepts one range per GET. AWS describes [parallel range requests](https://docs.aws.amazon.com/AmazonS3/latest/userguide/optimizing-performance-guidelines.html). | Merge contiguous spans locally. Fetch distant spans with bounded concurrency inside the worker while keeping one outstanding pipe request. |
| AWS Lambda | [Brooker et al., USENIX ATC 2023](https://www.usenix.org/system/files/atc23-brooker.pdf) describe a worker cache backed by an availability-zone cache and S3. | Start with coalescing simultaneous misses in one [private cache](../CACHE.md). Require authorization before sharing cached content across workers. |
| Nydus and Zstandard | [RAFS v6](https://nydus.dev/docs/concepts/rafs/) separates metadata, encoded chunks and plaintext digests. [Seekable Zstandard](https://github.com/facebook/zstd/blob/dev/contrib/seekable_format/zstd_seekable_compression_format.md) indexes independently compressed frames by compressed and decoded lengths. | If a future pack format compresses frames, index both lengths and verify decoded SHA-256. Storage framing gives no seek guarantee inside an application’s compressed stream. |
| JuiceFS | [Random writes produce slices](https://juicefs.com/docs/community/internals/io_processing/). Reads combine those slices with earlier data. | Keep a local overlay of changed ranges. Limit fragmentation by combining adjacent writes and compacting at checkpoints. |

## Implementation order

### 1. Share one range planner across readers and checkout

The [v1 format](../FORMAT.md) uses Gear chunks from 256 KiB to 16 MiB with a 2 MiB normalization point, a 4 MiB pack target and 128 KiB verification frames relative to each chunk. The [0.3 and 0.4 measurements](../ASSETS.md) confirmed both costs below. The examples describe the original behavior, excluding metadata and kernel readahead.

- The 0.3 mount rounded small requests to file-aligned 128 KiB buffers. [Blood](../../read.blood) rounds again to chunk-relative frames for small reads. Inside a large chunk starting one byte off the frame grid, a 4 KiB probe wholly within one frame can pull two full frames cold. Pass exact offsets to Blood and cache verified frames by store and digest.
- Partial checkout in 0.3 switched to a whole pack when it needs multiple pieces. Two adjacent 4 KiB files in a 4 MiB pack can cost 512× the selected bytes. Combine them into a single 8 KiB fetch and verify each chunk separately.

[The current adapter](../../bridges/mount.py) uses chunk-relative buffers and indexes cumulative chunk offsets for binary search. [The checkout planner](../../read.blood) coalesces adjacent and overlapping spans. For the next step, share planning across simultaneous reads. Group misses by pack and merge overlapping or adjacent ranges. Bridge a gap only within an explicit extra-byte budget when estimated transfer time for the gap is below the request latency saved. Discard unverified gap bytes. Install a full pack only after checking its complete hash. Preserve the [pinned reader’s failure semantics](../STREAM.md) and keep dense prefetch optional.

### 2. Make a small write cheap through publication

Today [copy-up](../../reference/driftfs/mount.py) copies the existing file into the spool on first in-place write. Later, [Packer.finish](../../write.blood) rechecks origin packs for reused chunks matching fresh input. These are two distinct costs.

[Content-defined boundaries can resynchronize after a prefix insertion](https://huggingface.co/docs/xet/en/chunking) even when every subsequent byte moves. A save that recompresses or reorders data may leave few matching runs. Measure reuse by comparing ordered chunk IDs across actual saves. Keep independently edited textures and caches in separate files where the application permits.

1. Journal the pinned base, inode, logical size, dirty extents and explicit zero ranges. Read the newest covering extent first. Shrink followed by extension must never expose old bytes. Freeze checksummed extents at [sync](../RECOVERY.md).
2. On seal, restart [Gear](../../chunk/chunk.blood) at the boundary before each edit, revisiting the old tail on append. Continue until a canonical cut rejoins the corresponding unchanged suffix. Fall back to EOF if cuts never realign. A temporary-file save followed by rename can still require a full scan.
3. Preserve origin verification for `replace`. For explicit range edits, require a verified immutable base protected against replacement and deletion before inheriting unexamined locators. Otherwise retain full validation. Keep conditional branch publication and recovery on conflict.

### 3. Version changes to metadata separately

[History comparison](../../history.blood) uses ordered chunk IDs. Changing the chunk profile can make equal bytes appear different. A future format needs stable logical identity, paged extent indexes and migration tests. One v1 entry must fit a 64 MiB decoded page. For a hypothetical 128 GiB file divided into 16 MiB chunks, 1,048,576 frame hashes alone occupy about 67 MiB as JSON before locator overhead.

## Release tests

Replay cold and warm header probes, frame crossings, adjacent tiny files, sequential scans and eight simultaneous readers with injected latency. Count application bytes, metadata, origin bytes including retries, GETs, cache hits, peak memory and p95 latency separately. Require one frame and one contiguous 8 KiB fetch respectively in the two cold examples above. A corrupt second frame must fail the entire mount request.

Compare an in-place 4 KiB edit, prefix insertion, append, shrink and regrow, and a save through rename against full ingest. Include compressed and uncompressed scenes with external assets. Record local spool writes, seal reads and uploaded bytes separately. Require identical canonical chunks, a byte-exact cold restore, recovery after interruption at each sync, and no stale branch overwrite.
