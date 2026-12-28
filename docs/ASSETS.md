# Working with Blender scenes and large assets

**Use a pinned read-only mount while discovering inputs. Export complete files when the job must run offline.** Use a byte range when the caller knows which part of one file it can safely decode. A missing library can leave Blender with an incomplete scene even when the open operation succeeds.

| Task | Interface | What it guarantees |
| --- | --- | --- |
| Read a 4 KiB header | `drift cat ID PATH --offset 0 --length 4096` | Reads covering chunks or verification frames. Check the exit status before trusting the output. |
| Open, link or browse | [Linux mount](STREAM.md) at an immutable ID | All indexed names are visible, payloads load on demand. An immutable ID protects against branch movement. |
| Extract a shot and its library | `drift checkout ID NEWDIR --only shot.blend --only tiles/Terrain_03.blend` | Selected files are complete. Relative layout and ancestor directories survive. Add every required external input. |
| Warm a dense working set | `drift prefetch ID --only PATH --cache DIR` | Verifies and caches entire covering packs subject to [budget and eviction](CACHE.md). Offline availability requires a separate test. |
| Publish one edited library | `drift replace PATH FILE -b TASK --base ID` | Preserves unrelated paths. For multiple edits use [apply](APPLY.md). Never push a partial checkout as the whole tree. |

A regular sparse file would return zeros for holes. Keep unfetched bytes behind a reader that can verify each fetch or return an error. Selection is an I/O optimization. All users of the store must already be trusted.

## Discover, export and verify

1. Resolve the source once with `pin=$(./drift head main)`. Expose that ID to the read-only mount. Keep credentials with the mount operator. Give a separate disposable worker a read-only view, no network and no secrets.
2. Inside that worker run `python3 -I -B scripts/blender_inputs.py /export shots/orb.blend --commit "$pin"`. The [scanner](../scripts/blender_inputs.py) records the entry, linked libraries, image owners, packed files and unresolved paths. It disables scene scripts. Blender can follow external library paths before it returns control, so the worker’s filesystem isolation matters.
3. Check the exit status, review the dependency list and compare the claimed ID with the independently pinned mount. Unresolved inputs return 3. A clean report is a candidate list. It cannot account for every simulator, script, tile, cache or future frame. The recorded ID is an operator-supplied label.
4. From a trusted process, [preview the cost and set limits](CHECKOUT-PLAN.md) with `scripts/checkout_plan.py "$pin" --blender-inputs reviewed.json`. You can also pass each reviewed relative path as its own `--only` argument to a new checkout. Never evaluate a generated shell command. Unmount, remove access to the original input and store, then load or render the subset again. Compare against the complete reference. Keep the pin, application version, frame range and test outcome with the job record.

The [executable render test](../tests/blender_render.py) implements these steps for a generated project. The scene includes a decoy image beside the entry and a checker texture relative to a linked model. After deleting the source, discovering on FUSE, checking out three files and detaching the store, **all 4,096 decoded RGB pixels matched** a full 64 × 64 Cycles CPU render. Substituting a blue texture changed 1,695 pixels. [Render evidence](benchmarks/render-04.json) includes the pixel digest, the preflight estimate and the actual logical GETs. The checkout used exactly the predicted three GETs. The planner’s own metadata reads are separate.

A [three-frame regression](BLENDER-SEQUENCE.md) uses an explicit versioned job for an image sequence. The scanner correctly signaled an unsupported dependency. A separate preflight rejected a missing last frame and a wrong image under the expected name. Six selected files sufficed to render frames 101–103 with all [12,288 decoded pixels matching](benchmarks/blender-sequence-04.json). This covers the declared jobs. Other scenes require independent checks.

## What changed in the reader

The controls use the same generated inputs and Linux x86-64 userspace under local emulation. [0.3 measurements](benchmarks/sparse.json) and [0.4 measurements](benchmarks/sparse-04.json) use native logical I/O counters in a directory store. Metadata can vary slightly across runs. Payload rows subtract the measured metadata for that exact commit.

| Cold operation | 0.3 | 0.4 | Explanation |
| --- | ---: | ---: | --- |
| Extract two neighboring 4 KiB files | 3,153,920 payload bytes | 8,192 payload bytes | The selected chunks share one range. The [HTTP fault test](../tests/s3_faults.py) also observed exactly one pack GET with `Range: bytes=0-8191`. |
| Read 4 KiB inside a misaligned chunk | 262,144 payload bytes | 131,072 payload bytes | The bridge now aligns to the actual chunk’s frame grid. This probe exercises the mount adapter without kernel readahead. |
| Extract one file next to 32,768 unrelated files | 138 GETs, 133,294 bytes | 3 GETs, 16,536 bytes | The client reads the descriptor, one relevant page and the data. This placement puts root and selected file on one page. |

The first row is a 385-fold reduction in payload for that case. The [planner](../read.blood) merges adjacent or overlapping missing spans below half-pack coverage. At or above half coverage it reads the full pack. Identical spans share a transfer and cache installation. The [page selector](../objects.blood) still reads the complete commit descriptor. Mount startup still loads every page.

## Actual Blender 5.3.1 reads

The [fixture](../scripts/blender_fixture.py) generates eight terrain meshes of 262,144 vertices and 261,121 quads each. It saves a 138.57 MB scene, a seekable Zstandard version of about 53.47 MB and a 0.49 MB shot linked to one 17.40 MB library. It removes the source before reading. Each cell uses a new kernel mount and Blender process. Catalog operations validate all names. Link and open operations verify the mesh counts and vertex-coordinate hashes.

The table shows decimal MB of logical storage reads including metadata. The 0.4 Blender runs used the exact executable from Boat in a separate local x86-64 Linux environment under emulation. The first two columns use the default range reader without an application disk cache. The third uses a fresh private disk cache, which can reuse identical bytes within the same operation. See the raw [0.3](benchmarks/blender.json) and [0.4](benchmarks/blender-04.json) directory-store results. Blender’s serialization and compressed sizes can vary between runs. These are individual observations, with no latency or production cost claim.

| Operation | 0.3 ranges | 0.4 ranges | 0.4 fresh disk cache |
| --- | ---: | ---: | ---: |
| List eight objects, uncompressed | 28.58 | 14.44 | 9.68 |
| Link one mesh, uncompressed | 59.58 | 29.87 | 25.10 |
| Open all meshes, uncompressed | 289.37 | 146.58 | 48.60 |
| List eight objects, compressed | 28.26 | 14.59 | 13.15 |
| Link one mesh, compressed | 38.06 | 19.43 | 18.12 |
| Open all meshes, compressed | 103.39 | 53.52 | 41.17 |
| Open shot with one linked tile | 34.49 | 17.94 | 17.81 |

A separate [loopback VersityGW 1.12.0 run](benchmarks/blender-gateway-04.json) used the S3 bridge for 28 fresh mounts and four file selections. With no disk cache, listing the plain scene read 14.44 MB, linking one mesh read 29.87 MB, opening all eight read 146.58 MB and opening the linked shot read 17.94 MB. Reading full packs for the shot used fewer logical GETs (13 versus 146) and more bytes (36.20 MB versus 17.94 MB). These counters exclude transport overhead and SDK retries. This experiment used no AWS account.

Thirteen of fourteen warm mounts across the two backends needed just the 64-byte branch lookup. The other one listed the compressed file on the directory store and read an additional 128 KiB frame. A warmed cache does not prove offline readiness. A range reader can read more than the file length because requests overlap. Repeated geometry and content-addressed cache hits can also reduce storage reads below file length. A developer working on a whole scene may prefer a verified local extraction. A worker targeting one independently stored tile has a smaller dependency set. With only `shot.blend`, Blender reported a successful open and one missing library. Adding the tile produced the expected mesh.

## Saving a one-vertex edit

In each of five independent trials, a fresh Blender process moved one vertex 0.5 units along Z in each layout, saved the file and replaced it on a new branch. The [edit fixture](../scripts/blender_edits.py) verified both histories, compared the restored bytes and reopened the generated scenes. All layouts produced the same edited vertex hash. Logical chunk reuse counts bytes whose content IDs occur in the previous version of that file. Values are medians. Replacement counters include metadata. [All five trials](benchmarks/edits-04.json).

| Layout | Matching chunks | Logical bytes reused | Origin reads | Writes |
| --- | ---: | ---: | ---: | ---: |
| Plain scene | 76 / 77 | 135.04 MB | 73.30 MB | 3.58 MB |
| Compressed scene | 26 / 31 | 39.06 MB | 35.66 MB | 14.46 MB |
| Linked tile | 9 / 10 | 14.07 MB | 19.28 MB | 3.37 MB |

The plain scene reused 76 chunks and the linked tile reused nine every time. The compressed scene reused 26 chunks in four trials and 23 in the fifth. Its writes ranged from 14.46 to 23.41 MB. A previous [single run with a local build](https://github.com/mwufi/astra-fs/blob/7e77ca2a454559427cf2223e40091b29d3be1e64/docs/benchmarks/edits-04.json) happened to reuse 30 chunks and write only 2.91 MB. The generated compressed bytes differ across saves. One changed vertex does not imply one changed storage chunk.

The writer still scans new input and verifies reused locators at the origin. Packs can include other data. This explains the tile’s read count exceeding its size. A change to topology, save order or compression can affect far more bytes than this edit. A 4 KiB input edit in the separate [512 MiB Boat test](RESULTS.md#read-and-publication-costs) also incurred nearly a full file of verification reads.

## Reproduce the measurements

Use a trusted Linux x86-64 build. The first two commands use generated files in fresh stores. The Blender experiments need an isolated Python 3.13 environment with [bpy 5.3.1](https://pypi.org/project/bpy/5.3.1/), NumPy 2.5.5, mfusepy 3.2.0, the required system libraries and access to FUSE 3 for mounts. The optional gateway run also needs boto3 and the trusted VersityGW executable described in the [lab guide](TEST-LAB.md). It creates a fresh private store and disposable credentials on loopback. It never needs a real bucket.

```sh
python3 scripts/sparse_fixture.py ./drift
python3 scripts/exploration_fixture.py ./drift --compare
python3 -I -B tests/blender_inputs.py
python3 -I -B tests/blender_render.py ./drift
python3 -I -B tests/blender_sequence.py ./drift
python3 -I -B scripts/blender_fixture.py ./drift --all-modes
python3 -I -B scripts/blender_edits.py ./drift
python3 -I -B scripts/blender_fixture.py ./drift --gateway /path/to/versitygw --all-modes
```

The research notes cover [sparse checkout and virtual files](research/SPARSE.md), [chunk retrieval, packs and extents](research/CHUNKS.md), and [Blender, OpenUSD, textures and simulations](research/BLENDER.md).
