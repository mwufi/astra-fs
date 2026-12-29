# Small reads on a mounted drive

For 128 scattered 4 KiB reads from a 64 MiB asset, the drive received **512 KiB** from the gateway, down from **16 MiB**. The native reader fetched **14.41 MiB** of pack data to authenticate those ranges. A second pass used only the drive cache. The two byte counts describe separate links.

![Before and after transfer costs for 128 scattered reads](benchmarks/gateway-ranges.svg)

## How a seek works

- The [gateway](../bridges/cloud/http.py) enables TCP_NODELAY. It writes HTTP headers and the body separately, so a small reply could otherwise wait for the client to acknowledge the headers. The [synchronous write benchmark](LSVD-BENCHMARK.md) measures this effect separately.
- The [drive](../mac/Drive/filesystem.py) enables small reads only when authenticated `GET /v1/access` advertises `"small_ranges": true`. Older gateways and background uploads retain full-page reads.
- The [page cache](../mac/Drive/journal.py) can fetch one exact range of up to 16 KiB inside a single 128 KiB page for a file larger than a page. Reads starting at byte zero retain the usual first-page read. Large requests and requests crossing a page boundary keep the existing page coalescing.
- A repeat or subset reuses verified bytes. A second miss in that page fills it. A cached prefix is reused when filling the first page of a request. For a range inside a page, filling the page can retransmit up to 16 KiB to avoid a second round trip. Accesses hitting full pages favor a full page on the next miss in that file.
- Every partial result consumes one full cache slot. Keys include the pinned revision, path and page offset. A failed read never installs unverified bytes. The sparse writer sees only complete cached pages when comparing old and new bytes, protecting untouched gaps and explicit writes of zeros.

The gateway still verifies authorization for each request. The client checks the commit, ETag, exact range, length and SHA-256. [Blood](../read.blood) checks the complete storage verification unit. Frames restart at chunk boundaries. A small range can avoid touching extra frames when a file-aligned page straddles a boundary. At an aligned frame, the same 4 KiB range can still cost 128 KiB from storage.

## Native gateway cache

**Version scope.** The 0.7.2 release supports the adaptive single-file reads above and a separate frame cache per snapshot. The shared cache, Mac R2 read-ahead and optional batches below describe source revision `b90a894`. They postdate that release. The storage format remains v1.

A gateway started with `--bin` shares one [verified frame cache](../bridges/mount.py) across clients and pinned views of the same [origin](../bridges/cloud/origin.py) by default. Each request still needs authorization, a resolved pin and its index. The reader looks up the expected SHA-256 and length in that index. It checks every slice of a native reply before admitting any of them. The cache holds up to 512 frames of at most 128 KiB each, or 64 MiB of payload across all pins. Closing a reader leaves its frames available until the cache evicts them or the origin closes.

- A rename, copy or new pack layout can reuse the same verified bytes. Changing the digest or length rules out a hit on the old entry. Opening another pin can still fetch metadata. Branch lookups still resolve the current head.
- A warm frame can bypass a blocked reader pipe. [The contention probe](../tests/bench_read_contention.py) still observed waits in the drive filesystem and NFS handler. Concurrent cold misses on one reader serialize.
- The drive page cache, gateway frame cache and [optional disk cache](CACHE.md) have separate budgets. `DRIFT_CACHE_BYTES=0` bypasses disk caching. It leaves the in-memory frames enabled. A gateway cache hit still counts toward HTTP `file_bytes` when it serves the client.

In a [synthetic Moto test](../tests/test_streaming_cost.py), a 512 KiB range spanned four warm frames. After a 4 KiB edit in one frame, the next pin needed 128 KiB of pack payload to serve the same range. The next 512 KiB and the original pin's repeat needed zero pack bytes. [Two-client checks](../tests/test_bench_reuse_frames.py) also cover a repacked copy and edits inside and outside the requested frame.

### Read-ahead in the Mac R2 helper

Only the [Mac R2 workspace helper](../mac/Local/r2.py) enables `stream_reads` with Blood. Standalone gateways keep demand reads even with S3. Since `94c171e`, each pinned snapshot tracks up to eight paths independently. Alternating two clips preserves both sequences. Tracking a ninth path drops the least recently used sequence.

For files at least 1 MiB long, the [adapter](../bridges/mount.py) counts consecutive aligned 128 KiB pages, including cache hits. An unaligned read or a read of any other length clears that path’s history.

* With no history and a start at byte zero, a miss can trigger read-ahead on page **three**.
* Starting elsewhere or jumping within a tracked path, including rewinding to zero, delays read-ahead until page **four** of the new sequence.

An eligible miss can fill toward the next logical MiB boundary or EOF during the read. Cached frames and chunk layout can shorten the fill. In the [aligned tests](../tests/test_stream.py), alternating the first eight pages of two clips took three native pipe requests per clip (128, 128 and 768 KiB). Reading 16 consecutive pages from one clip added a fourth request of 1,024 KiB. Storage GETs can differ from pipe requests.

In [five synthetic layouts](benchmarks/scan-layout.md), alternating two 8 MiB clips took a median of 31 pack GETs with read-ahead versus 132 on demand. Three-page seeks starting at 768 KiB matched demand costs. Stopping after three pages **from zero** still fetched a median 1 MiB for 384 KiB requested.

## Optional small-file batches

For a read-only Linux workload that opens many tiny files, enable `--batch-small` on [`scripts/astra_gateway.py`](../scripts/astra_gateway.py) alongside `--bin`. The default is off. `--reference` rejects the option. The Mac helpers leave it off. Use a matching native build whose `drift --help` lists `serve` with `--batch-small` (introduced in `640ac3e`). Development binaries can still report `0.7.2`. Check the binary first. The gateway passes the flag to every reader it starts and advertises its configuration without probing the binary.

With the [Linux live client](LIVE-MOUNT.md) configured, check for `"batch_small": true` in the output of `access` (authenticated `GET /v1/access`). A gateway with batching disabled omits the field. Use a fixed commit and a dedicated, empty mountpoint.

```sh
python3 -IB scripts/astra.py access
pin=$(python3 -IB scripts/astra.py head) &&
    python3 -IB scripts/astra_mount.py "$HOME/Astra-review" --read-only --pin "$pin" --preload-small
```

[`--preload-small`](../scripts/astra_mount.py) requires both `--read-only` and a full `--pin`. It loads the tree and sends at most one batch before mounting. It walks visible regular files in sorted path order, skips empty files and files over 16 KiB, and stops at the first candidate that would exceed any count or byte limit below. No candidates means no POST. Preloaded bytes stay separate from the page cache for this pin. Other files use ordinary reads.

The tree omits physical locators. A small file with several chunks or a fragmented selection can cause the whole preload to fail. A missing capability or invalid reply also stops startup. Omit `--preload-small` to mount the same pin on demand.

### HTTP contract

Send an authenticated `POST /v1/small` with no query, `Content-Type: application/json` and a fixed-length UTF-8 JSON object containing exactly `commit` and `paths`. A viewer token suffices. The capability is independent of `small_ranges`.

| Field or limit | Requirement |
| --- | --- |
| `commit` | Full 64-character lowercase hexadecimal ID. Branch names are rejected. |
| `paths` | Array of 1–2,048 distinct, valid relative path strings in the desired response order |
| File | One whole regular file per path, 1–16,384 bytes, exactly one chunk |
| Request and response | Up to 256 KiB of encoded JSON and 1 MiB of file bytes |
| Physical layout | At most 64 contiguous runs after combining touching or overlapping spans within each pack |

A successful response is HTTP 200 with `application/octet-stream`, `Content-Length`, `X-Astra-Commit` and `X-Astra-SHA256` over the concatenated bytes. There are no separators. The client checks the pin, length and body digest, splits by pinned tree sizes in request order and verifies every file's `content_id` before installing any bytes. Successful batches increment `small_batches`, `small_files` and `file_bytes` in `/v1/meter`. They bypass the shared frame cache.

Malformed selections, duplicate paths, empty files and multi-chunk files return HTTP 400. A disabled route, unknown commit or unavailable file returns 404. Exceeding the JSON, file count or byte limits returns 413. More than 64 runs or a failed native integrity check returns 502 without a partial batch. See the [pipe protocol](STREAM.md#optional-small-file-request), [gateway tests](../tests/test_gateway_small.py) and [preload tests](../tests/test_pinned_preload.py).

## Results

The following measurements compare the two drive page policies before the shared cache and batch changes. The [raw paired trials](benchmarks/gateway-ranges.json) use eight pairs per workload on each machine. Each timing is the median of the eight per-run means in microseconds per application read. The left value uses full pages and the right value uses adaptive reads. Both variants enable TCP_NODELAY. Each pass issues 128 application reads except the 16 MiB scan in 4 KiB units, which issues 4,096. All repeat passes transferred zero file bytes.

| Workload | Boat x86-64, µs | Mac arm64, µs | HTTP response body | HTTP requests |
| --- | ---: | ---: | ---: | ---: |
| Random 4 KiB | 1,834 → 1,377 | 681 → 495 | 16 MiB → 512 KiB | 128 → 128 |
| Random 16 KiB | 1,515 → 1,140 | 605 → 497 | 16 MiB → 2 MiB | 128 → 128 |
| Scattered 8-byte pointers | 1,260 → 940 | 617 → 453 | 16 MiB → 1 KiB | 128 → 128 |
| Four 4 KiB reads per page in 32 clusters | 497 → 426 | 212 → 224 | 4 MiB → 4 MiB | 32 → 33 |
| 512 KiB scan from zero in 4 KiB reads | 88 → 115 | 29 → 30 | 512 KiB → 512 KiB | 4 → 4 |
| 512 KiB scan after a seek in 4 KiB reads | 52 → 95 | 30 → 36 | 512 KiB → 512 KiB | 4 → 5 |
| 16 MiB scan in 4 KiB reads | 73 → 85 | 23 → 22 | 16 MiB → 16 MiB | 128 → 128 |
| 16 MiB scan in 128 KiB reads | 2,957 → 2,407 | 667 → 660 | 16 MiB → 16 MiB | 128 → 128 |
| Random 4 KiB in aligned 2 MiB chunks | 1,804 → 1,129 | 726 → 585 | 16 MiB → 512 KiB | 128 → 128 |

Random 4 KiB reads were faster in seven of eight pairs on Boat and eight of eight on the Mac. Repeat reads averaged 5.66 → 3.89 µs on Boat and 2.05 → 1.45 µs on the Mac by the same aggregation. A short scan following a seek was slower in every pair on both hosts. Its first small request costs an extra round trip before the full page is cached. On the shared Boat guest even identical 128 KiB request paths showed large timing differences. The byte and request counts were stable across trials.

In the last row, Boat used a real 2,164,260,864-byte file and every read began beyond 2 GiB. A 2 GiB prefix of unique data preceded the measured 16 MiB. The Mac used the same 16 MiB region without the prefix. Both policies fetched exactly 128 verified frames totaling 16 MiB from the underlying store. For the ordinary random 4 KiB workload, pack reads fell from 132 to 116, and bytes from 16,812,201 to 15,109,242.

### Where time went

In a separate four-pair instrumented Boat replay, full-page random 4 KiB reads spent 1,870 µs per operation in the HTTP client request. Within that interval, authentication took 194 µs and snapshot reads took 695 µs, including 634 µs in the persistent native reader exchange. Adaptive reads measured 1,188 µs, 138 µs, 516 µs and 500 µs respectively. Each is a median of per-pass means. The intervals nest and these runs include timing hooks. The same Blood process stays open for the pinned view across all 128 requests.

### Scope and reproduction

[The replay](../tests/gateway_read_benchmark.py) uses the [LSVD lab input and seed](../scripts/lsvd_lab/workload.py), the Linux drive operation adapter on both hosts, a real authenticated loopback HTTP gateway, a release Blood executable and a temporary directory store. Each trial starts a fresh client, gateway and reader. Variants alternate order. It checks each returned byte against the input. The native pack counters subtract a separate metadata-only session. HTTP counts exclude headers. Kernel page caches stay enabled. Timing excludes setup, file open, the kernel mount path, Finder, R2 and WAN latency.

Use a trusted checkout with Blood 0.0.25 and Python 3.12. The optional `--large` run needs more than 2 GiB of temporary disk space.

```sh
blood build --release -o drift
export DRIFT_BIN="$PWD/drift"
python3 -IB tests/test_gateway_ranges.py
python3 -IB tests/gateway_read_benchmark.py --rounds 8
python3 -IB tests/gateway_read_benchmark.py --large --rounds 8
python3 -IB tests/gateway_read_benchmark.py --profile --rounds 4
```

### Check the packaged Mac meter

A [separate wire test](../tests/gateway_ranges_moto.py) uploads the same asset through the packaged helper, deletes the local source and opens two new reader profiles. It uses a private loopback Moto endpoint with synthetic credentials. On Apple Silicon the emulator served 132 HTTP 206 pack responses totaling 16,812,201 bytes for full pages and 116 totaling 15,109,242 bytes for adaptive reads. The authenticated R2 meter agreed byte for byte with the emulator in both trials. Neither repeat pass caused an S3 request. Real Cloudflare latency and billing remain unmeasured.

Use a [Moto-enabled Python environment](TEST-LAB.md) with `pip` on the build path. The helper packages its pinned SDK from wheels. To use existing wheels offline, set `ASTRA_R2_WHEELS` to their directory.

```sh
DRIFT_TEST_MOTO=1 ASTRA_TEST_BLOOD="$PWD/drift" python3 -IB tests/gateway_ranges_moto.py
```
