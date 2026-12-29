# Random writes and sparse reads

A ten-byte overwrite inside a 16 MiB chunk can read and write **128 KiB each way** through [the gateway](GATEWAY.md#edit-part-of-a-large-file). A ten-byte edit across two adjacent frames costs 256 KiB each way. For a 4 KiB overwrite inside a full frame, Blood can verify 128 KiB and **write only 4 KiB**. These are logical pack payloads from local tests. Client traffic, metadata, restore and retained storage have different costs.

## How a patch works

The LSVD-inspired part is the mapping of logical offsets to immutable storage. A patch writes fresh bytes to new packs and publishes an updated mapping with the existing branch compare-and-swap. The previous pin and unedited files keep their original locators. Each commit is readable on its own, without replaying a chain of deltas.

1. Resolve the exact base. Validate the request and charge the full lengths of touched **original** chunks against the 64 MiB limit before any source pack I/O. Five edits in five different 16 MiB chunks still fail with HTTP 413. The 256-part limit and independent 4 MiB limits on decoded parts and new suffix still apply.
2. For a sparse edit, use the affected chunk's existing 128 KiB frame hashes as ordinary [v1 locators](FORMAT.md#physical-layout). Frame zero begins at the chunk's physical pack offset. The final frame may be short. Unaffected chunks stay intact.
3. Fetch touched units directly from storage, combining adjacent physical ranges without gaps. Verify each length and SHA-256 even on full overwrite. Whole-chunk reads check the chunk and all frame hashes. Missing, short or mismatched input fails publication. The gateway trusts unexamined hashes from the pinned index as it does for unchanged files. A patch cannot detect damage confined to those bytes. Use full verification for that guarantee.
4. Preserve bytes before `keep`, zero-fill the new suffix, then apply the ordered parts. A frame-aligned truncation can discard complete frames without reading them. A short tail can absorb tiny appends. Blood can reuse verified portions on either side of a changed range. The packer deduplicates identical new bytes within the request. Byte-identical overwrites retain the original locators, including when another chunk changed.
5. Publish the page and descriptor, then conditionally advance the branch. Rejected or racing writes cannot replace the winning head. A failed publication can leave unreachable immutable objects.

`content_id` identifies an ordered sequence of chunk hashes and lengths. Re-ingesting a file or reverting a patch by writing back old bytes can produce the same file bytes with different boundaries, a different ID and a visible history change. Use a whole-file digest for byte equality. A native or reference restore needs the old packs as long as the new index references any part of them.

## Metadata and reads

A v1 locator needs a hash of its exact bytes. The writer cannot derive a hash for an arbitrary unchanged run by concatenating frame hashes. One changed maximum-size chunk can become 128 frame locators. The 64 MiB source limit permits at most 511 additional locators from this step. The reference writer stops there and retains the original boundary for edits touching every frame.

For in-place overwrites, Blood hashes retained slices directly from the verified frame buffer and points each at its original pack and adjusted offset. The new pack contains the changed runs in logical order. A later save touching those same runs reads adjacent physical ranges together, even when the logical ranges are far apart. A fully touched parent still gets both the whole-chunk and individual frame checks.

One v1 frame can straddle two aligned 128 KiB file ranges. Blood allows up to two patch parts per frame. Each clipped part and its share of the bytes saved must cover two additional decoded locators (332 bytes). Tiny, crowded, resized or over-budget units use the previous overlay path. A short final frame qualifies only during its parent's split. Every resulting piece is shorter than one frame and cannot split again. A cold read spanning the original frame can require three GETs for one interior edit or five for two. A read contained in a single new piece needs only that piece.

Each patch part can introduce at most two new boundaries, so Blood can add up to 512 more locators from 256 parts, plus a possible new suffix. The writer budgets 8,192 short locators per file for expansion, counting existing locators of at most 128 KiB. It also estimates the decoded index size against the 64 MiB single-page limit, reserving 64 KiB for the path, attributes and suffix. In preflight a promoted frame costs one slot (100 decoded bytes after retiring the old hash). Blood reserves two slots per potential extra locator (166 bytes). This conservative charge can stop splitting early. The cap governs expansion and also works with existing files above the threshold. The reference writer uses filtered zlib compression on pages containing a file with multiple full frame locators. Blood uses its normal v1 page encoder. Both writers restore the same bytes with the existing schema. Locator boundaries, `content_id` and traffic can differ between writers.

The reference reader fetches verified ranges independently of prior misses. It joins adjacent cold frame locators in a single read and splits around cached ranges. Sparse access to unrelated small files may now issue more GETs during a tree walk. Use explicit prefetch to warm whole packs. Native selected checkout counts the union of missing spans after cache verification and [bounds fragmented reads for dense selections](benchmarks/workset-hot-chunks.md). Full checkout and verification still fetch entire referenced packs, including obsolete bytes. The native range reader groups physically adjacent cold frames within a pack up to its request limit. It verifies each digest before admitting the corresponding bytes.

## Native patch command

With `--bin`, the gateway writes a private manifest and invokes [Blood](../patch.blood). Blood validates the manifest, reads the pinned file page and any additional ancestor pages, verifies fresh source ranges, and replaces the affected page in the descriptor. It never stages the complete old file. The reference mode implements the same edit and admission rules.

```sh
./drift --store "$store" --stats patch --base "$pin" -b main -m "Save" -- "$path" "$manifest"
```

The manifest is one regular file. It starts with the seven ASCII characters `PATCH/1` and one LF byte. All integers are unsigned 64-bit little-endian values. Write `size`, `keep` and the part count, then repeat `offset`, `length` and exactly `length` raw bytes for each part. The maximum encoded size is 4,198,432 bytes. Empty parts, overlap, out-of-order ranges, trailing bytes, invalid lengths and truncated records fail before any pack I/O. The target path and base are separate CLI arguments.

Success prints one JSON object with `commit`, `patch_read_bytes`, `patch_write_bytes`, `patch_pack_gets` and `patch_pack_puts`. The optional stderr stats include metadata. A conflict exits 3. Check the current head after any uncertain result before retrying. The HTTP response contains only `commit` unless the caller requests an [optional patch receipt](GATEWAY.md#optional-patch-receipt). The gateway adds the four pack counters to its meter after success.

## Repeat the measurement

From the checkout root, use Python 3.10 or later with assertions enabled. The probe uses generated inputs, a disposable directory store and fresh readers. It verifies and restores each new pin, compares the original bytes and checks the unchanged clone. The reference run fixes the edit timestamp for reproducible compression. The native run uses the actual commit time and subtracts metadata-only reads when a disk cache is unavailable. An extracted baseline avoids switching branches.

```sh
baseline=$(mktemp -d)
git archive 52441c9 bridges reference store | tar -x -C "$baseline"
python3 -IB tests/patch_probe.py --root "$baseline"
python3 -IB tests/patch_probe.py
blood build --release -o drift
export DRIFT_BIN="$PWD/drift"
python3 -IB tests/patch_probe.py --bin "$DRIFT_BIN"
python3 -IB -m unittest discover -s tests -p 'test_patch*.py'
python3 -IB tests/test_astra_gateway.py
```

The table uses Python 3.12.8 and zlib 1.2.12. Compression sizes can vary by library. Each row used **one pack GET and one pack PUT** on both versions. Metadata includes compressed pages, the commit and the 64-byte ref. The rows exclude retries, protocol overhead, latency and cloud billing.

| Fixture and edit | Baseline pack read / write | New pack read / write | Metadata bytes before → after |
| --- | ---: | ---: | ---: |
| Random data, ten bytes inside frame 96 | 16 MiB / 16 MiB | 128 KiB / 128 KiB | 5,732 → 6,420 |
| Random data, ten bytes across frames 95–96 | 16 MiB / 16 MiB | 256 KiB / 256 KiB | 5,779 → 6,484 |
| Repeated bytes, ten-byte tail change | 16 MiB / 16 MiB | 128 KiB / 128 KiB | 649 → 1,242 |
| Same file after the tail change, forty one-byte overwrites | 16 MiB / 16 MiB | 5 MiB / 128 KiB | 693 → 1,182 |

The random fixture uses two paths sharing one forced 16 MiB chunk. For the inside edit, the decoded page grew from 17,677 to 29,836 bytes. The compressed page grew from 5,410 to 6,098 bytes. Encoding the split page at the original zlib level 1 would take 6,955 bytes. The forty-page fixture has identical changed frames, so the packer writes one copy. Distinct changed frames generally cost more.

Blood 0.0.25 on Linux and macOS ARM reproduced all four pack byte and operation counts. The native inside and crossing runs wrote 6,601 and 6,661 metadata bytes respectively, including the ref. Native page sizes can vary with the timestamp. The [native tests](../tests/test_patch_native.py) compare the locators against the reference writer and account for the exact descriptor, page and ref bytes in `--stats`.

Three cold one-byte reads in unaffected frames each fetched 131,072 bytes. Repeating the first read fetched zero with a working cache. A build without disk cache installation pays for another cold read in a fresh process. Four scattered 4 KiB files from one 4 MiB pack cost 4,096 bytes each, then zero on a repeat. The baseline fetched 4,096, 4,096, 4,194,304, zero and zero bytes respectively. The earlier unbounded frame-splitting experiment triggered that same third-miss behavior on a 16 MiB pack.

## Durable spread writes in Blood

[The paired probe](../tests/patch_spread.py) uses a native push of a generated 64 MiB incompressible image. It chooses 128 distinct full verification frames from the resulting Gear chunks, then picks one aligned 4 KiB file block inside each. Each block carries a distinct replacement, totaling 524,288 bytes. The sequential control submits those bytes as one contiguous overwrite at offset zero. A second spread case (`grid`) selects aligned 128 KiB file windows independently of Gear boundaries. Four pairs of writes then share a verification frame.

Build the baseline and candidate with the same release toolchain and CPU setting. Use their absolute paths in the commands below. The benchmark prints the raw wall times, medians, pack and metadata traffic, locator counts and cold read costs as JSON lines.

```sh
baseline=$(mktemp -d)
git archive 9cf926d | tar -x -C "$baseline"
(cd "$baseline" && blood build --release -o drift)
blood build --release -o drift
python3 -IB tests/patch_spread.py --before "$baseline/drift" --after "$PWD/drift" --repeats 11
python3 -IB tests/patch_spread.py --before "$baseline/drift" --after "$PWD/drift" --repeats 11 --origin --cases spread sequential
```

Each pair alternates execution order. Each trial gets a private local store with links to the original immutable objects and a separate branch ref. Timing covers child launch, manifest reading, metadata, verified ranges, immutable writes, syncs and the conditional branch update through process exit. The separate `--origin` series times `Origin.patch` from a decoded request through reply validation, including manifest creation. It excludes HTTP, client journaling and request decoding. CPU time covers only the child. Fresh processes restore and compare the result, check the original pin and probe cold reads outside the timer. OS caches are uncontrolled. These runs exercise normal durable publication on shared machines without simulating a power loss.

| Spread write, local CLI | 9cf926d | Blood with retained slices |
| --- | ---: | ---: |
| Pack reads | 16,777,216 B / 101 GETs | 16,777,216 B / 101 GETs |
| Pack writes | 16,777,216 B / 4 PUTs | 524,288 B / 1 PUT |
| New immutable bytes including page and descriptor | 16,800,856 | 559,078 |
| Allocated bytes in new immutable files | 16,805,888 | 565,248 |
| Locators | 518 | 774 |
| Decoded / compressed page | 84,707 / 23,382 B | 125,343 / 34,532 B |
| Cold first changed block | 131,072 B / 1 GET | 4,096 B / 1 GET |
| Cold first changed frame | 131,072 B / 1 GET | 131,072 B / 3 GETs |
| Full checkout pack bytes | 83,886,080 | 67,633,152 |

Source verification still reads 32 times the edit size. Pack output falls from 32 times the edit size to one. The larger compressed page accounts for most of the remaining overhead. Growth excludes the replaced 64-byte ref and directory blocks. CLI stats include that ref and three metadata operations in each direction. Timestamp-dependent compressed sizes can vary. Full checkout still needs the original packs.

The table reports median milliseconds for 11 alternating pairs per case on Blood 0.0.25 release builds. CLI and origin samples ran at different times, so subtracting their medians cannot isolate gateway overhead.

| Publication | Linux VM before → after | macOS ARM before → after |
| --- | ---: | ---: |
| CLI spread | 73.69 → 32.62 | 223.68 → 147.28 |
| CLI grid | 64.21 → 30.64 | 145.09 → 95.85 |
| CLI sequential | 9.20 → 8.29 | 64.95 → 74.81 |
| Origin spread | 52.55 → 27.57 | 283.94 → 133.96 |
| Origin sequential | 11.39 → 7.85 | 75.64 → 97.56 |

The spread CLI used 42.14 → 24.74 ms of child CPU on Linux and 39.26 → 25.84 ms on macOS. The grid wrote 16,273,757 → 524,288 pack bytes. Sequential publication used one 524,288-byte GET and PUT and added 545,133 immutable bytes in both builds. Wall times varied considerably. The Mac spread CLI candidate ranged from 73 to 875 ms. A separate 21-pair Mac repeat measured 140.11 → 80.34 ms for spread and 54.27 → 53.32 ms for sequential CLI publication. The corresponding origin repeats measured 238.24 → 143.09 ms for spread and 124.29 → 113.70 ms for sequential publication. These samples support a spread improvement and no clear sequential speedup.

### Where the time went

The Linux probe controls use the same set of touched parent chunks. The `noop` cases write back identical bytes. They still verify the source and durably publish metadata. In a separate diagnostic build, temporary clock reads around the range calls, verification loops, packer, page writer and publication measured these median times across 13 pairs. The diagnostics were excluded from the release timings above.

| Linux diagnostic, spread | Before (ms) | After (ms) |
| --- | ---: | ---: |
| Manifest, index and planning | 0.71 | 0.71 |
| Range reads | 4.79 | 2.83 |
| Verify source | 12.70 | 10.57 |
| Edit and pack, including full-pack flushes | 112.27 | 13.07 |
| Assemble locators and flush partial pack | 0.07 | 14.72 |
| Write page | 12.99 | 12.08 |
| Descriptor and branch CAS | 21.92 | 18.86 |

The final partial pack now carries the edited bytes, so its sync is included in the finish row. Medians of individual phases need not sum to the end-to-end median.

* With 30 pack GETs, increasing verified bytes from 3.75 MiB (`noop_short`) to 16 MiB (`noop_clustered`) raised verification from 2.36 to 11.06 ms in the candidate, about 0.71 ms per additional MiB. The ranges also grew from 0.61 to 2.03 ms.
* At a fixed 16 MiB, the 128 frame reads used 101 GETs for `noop` and 30 for `noop_clustered`. Time in the range calls rounded to 2.03 ms in both cases. Local timing did not resolve a reliable per-GET penalty. A remote store would still receive the 71 additional requests. The optimization removes three pack PUTs and leaves the first source GET count unchanged.
