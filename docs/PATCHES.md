# Random writes and sparse reads

A ten-byte overwrite inside a 16 MiB chunk can now read and write **128 KiB each way** through [the gateway](GATEWAY.md#edit-part-of-a-large-file). An edit spanning two adjacent frames costs 256 KiB each way. These are logical pack payloads from a local test. Client traffic, metadata, restore and retained storage have different costs.

## How a patch works

The LSVD-inspired part is the mapping of logical offsets to immutable storage. A patch writes fresh bytes to new packs and publishes an updated mapping with the existing branch compare-and-swap. The previous pin and unedited files keep their original locators. Each commit is readable on its own, without replaying a chain of deltas.

1. Resolve the exact base. Validate the request and charge the full lengths of touched **original** chunks against the 64 MiB limit before any source pack I/O. Five edits in five different 16 MiB chunks still fail with HTTP 413. The 256-part limit and independent 4 MiB limits on decoded parts and new suffix still apply.
2. For a sparse edit, use the affected chunk's existing 128 KiB frame hashes as ordinary [v1 locators](FORMAT.md#physical-layout). Frame zero begins at the chunk's physical pack offset. The final frame may be short. Unaffected chunks stay intact.
3. Fetch touched units directly from storage, combining adjacent physical ranges without gaps. Verify each length and SHA-256 even on full overwrite. Whole-chunk reads check the chunk and all frame hashes. Missing, short or mismatched input fails publication. The gateway trusts unexamined hashes from the pinned index as it does for unchanged files. A patch cannot detect damage confined to those bytes. Use full verification for that guarantee.
4. Preserve bytes before `keep`, zero-fill the new suffix, then apply the ordered parts. A frame-aligned truncation can discard complete frames without reading them. A short tail can absorb tiny appends. The packer deduplicates identical new bytes within the request. Byte-identical overwrites retain the original locators, including when another chunk changed.
5. Publish the page and descriptor, then conditionally advance the branch. Rejected or racing writes cannot replace the winning head. A failed publication can leave unreachable immutable objects.

`content_id` identifies an ordered sequence of chunk hashes and lengths. Re-ingesting a file or reverting a patch by writing back old bytes can produce the same file bytes with different boundaries, a different ID and a visible history change. Use a whole-file digest for byte equality. A native or reference restore needs the old packs as long as the new index references any part of them.

## Metadata and reads

A v1 locator needs a hash of its exact bytes. The writer cannot derive a hash for an arbitrary unchanged run by concatenating frame hashes. One changed maximum-size chunk can therefore become 128 locators. Further overwrites of those frames do not split them again. Dense edits touching every frame keep the original chunk boundary. The 64 MiB source limit permits at most 511 additional locators from splitting in one request, plus a possible new suffix.

The writer budgets 8,192 short locators per file for this expansion, counting existing locators of at most 128 KiB. It also estimates the decoded index size against the 64 MiB single-page limit, reserving 64 KiB for the path, attributes and suffix. When a split would exceed either budget it rewrites the affected whole chunk. The cap governs splitting, so it also works with existing files above the threshold. The reference writer uses filtered zlib compression on pages containing a file with multiple full frame locators. Blood uses its normal v1 page encoder. The v1 decoder and JSON schema are unchanged.

The reference reader fetches verified ranges independently of prior misses. It joins adjacent cold frame locators in a single read and splits around cached ranges. Sparse access to unrelated small files may now issue more GETs during a tree walk. Use explicit prefetch to warm whole packs. Selected checkout counts the union of physical spans and reads a whole pack at half coverage or more. Full checkout and verification still fetch entire referenced packs, including obsolete bytes. Native range reads can issue separate requests for adjacent locators.

## Native patch command

With `--bin`, the gateway writes a private manifest and invokes [Blood](../patch.blood). Blood validates the manifest, reads the pinned file page and any additional ancestor pages, verifies fresh source ranges, and replaces the affected page in the descriptor. It never stages the complete old file. The reference mode implements the same edit and admission rules.

```sh
./drift --store "$store" --stats patch --base "$pin" -b main -m "Save" -- "$path" "$manifest"
```

The manifest is one regular file. It starts with the seven ASCII characters `PATCH/1` and one LF byte. All integers are unsigned 64-bit little-endian values. Write `size`, `keep` and the part count, then repeat `offset`, `length` and exactly `length` raw bytes for each part. The maximum encoded size is 4,198,432 bytes. Empty parts, overlap, out-of-order ranges, trailing bytes, invalid lengths and truncated records fail before any pack I/O. The target path and base are separate CLI arguments.

Success prints one JSON object with `commit`, `patch_read_bytes`, `patch_write_bytes`, `patch_pack_gets` and `patch_pack_puts`. The optional stderr stats include metadata. A conflict exits 3. Check the current head after any uncertain result before retrying. The HTTP response still contains only `commit`. The gateway adds the four pack counters to its meter after success.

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
