# From a lookout to a district

One shot uses three terrain tiles and a shared beacon. Opening just those nine files cut logical store reads by **90.4%**. Exporting the same shot again used **zero GETs**. Adding one tile exposed an expensive case for the reader. It fetched almost five times the new data even with the first shot in cache.

## Reproduce

Build the Blood CLI from `ed66df875db7af638b6ff81906e5b9a459d22c9a` using Blood 0.0.25, `BLOOD_CPU=generic` and `blood build --release -o drift`. Run the [lab](../../tests/bench_asset_workset.py) from a checkout that contains the new script with Python 3.11 or later.

```sh
python3 -IB tests/bench_asset_workset.py /path/to/drift --trials 10 > workset.json
```

The [recorded runs](workset-ed66df8.json) share the identical `files` manifest, `packs` and `logical_bytes`. Each run retains its own binary digest, immutable pin, plans, counters, timings and stale checks. Capture generates a new commit ID. Compare file roots and counters across runs.

The lab writes two ASCII scene layers, 40 mesh layers with distinct RGB maps, one linked model, its texture and a decoy. It scans only this generator’s literal asset paths. A link such as `../textures/beacon.ppm` resolves from the model that owns it. Both shots follow this graph.

```text
shots/lookout.usda    → tiles/{10,11,21}/ground.usda
shots/district.usda   → tiles/{10,11,12,21}/ground.usda
                        ├─ ./stone.ppm
                        └─ ../../models/beacon.usda → ../textures/beacon.ppm
```

Each manifest entry carries a SHA-256 of the source bytes and the [Astra content ID](../../bridges/cloud/origin.py) over ordered chunk IDs and lengths. The script deletes the source after indexing, verifies both dependency lists against the intended tiles and checks every exported filename and digest. These checks cover file resolution and byte identity. The maps use custom asset attributes. A renderer, dynamic dependencies, shader evaluation and simulation caches are outside this lab. See the [Blender render tests](../ASSETS.md) for pixel comparisons.

## Checkout measurements

Both machines reported identical logical GET counts and bytes, including metadata. Times are medians of ten trials in milliseconds. Each trial uses private, initially empty application caches and fresh destination directories. The two expansion methods alternate order. Times include CLI startup, cache use and file creation. The final row includes copying the shared files. Digest checks and cleanup run separately. The OS page cache stays in place. This is a local directory store experiment with no network, mount or renderer.

| Operation | GETs | Bytes read | Mac arm64 ms | Linux x86-64 ms |
| --- | ---: | ---: | ---: | ---: |
| Full project, 85 files | 11 | 33,065,007 | 116.67 | 78.98 |
| Lookout, 9 files | 6 | 3,162,760 | 28.81 | 12.77 |
| Lookout again, hot cache | 0 | 0 | 11.26 | 7.67 |
| Prefetch Lookout packs | 5 | 11,819,056 | 31.50 | 23.85 |
| Export Lookout after prefetch | 0 | 0 | 17.82 | 17.35 |
| District, 11 files | 7 | 5,523,546 | 33.74 | 19.13 |
| District with Lookout cached | 2 | 3,934,872 | 17.27 | 13.61 |
| Three new files plus eight local copies | 2 | 787,256 | 11.77 | 6.88 |

**Budget planning separately.** The [planner](../../scripts/checkout_plan.py) predicted the exact cold reads for both shots. Its Lookout preview made another two metadata GETs for 15,180 bytes and took 116.5 ms on Mac and 74.0 ms on Linux in one run each. It starts a CLI process per path and ancestor. Reuse a reviewed plan at its pin. For one sparse export, prefetching whole packs saved one request but cost 3.74 times the bytes. Including the subsequent checkout, median elapsed time reached 53.05 ms on Mac and 42.29 ms on Linux.

## Why expansion re-reads data

The [reader](../../read.blood) first looks for a cached whole pack. On a miss it tests **selected** coverage against half the pack before looking for cached chunks. Tiles 10 and 11 cover 1,573,808 bytes of a 3,934,520-byte pack. Tile 12 brings coverage from 40% to 60%. That causes a whole-pack GET, including two already cached tiles and two unused tiles. The other request reads the 352-byte District layer.

The control uses another cache primed by a Lookout checkout at the same pin. It selects only the new layer and tile 12’s two files, then copies eight shared files from its verified Lookout export. The resulting District matched the ordinary export and took less time in all 20 pairs. This control requires a trustworthy immutable export. It provides no safety for copying an artist’s live edits.

**Next reader experiment.** Test the half-pack rule on the union of missing spans after verifying cached chunks. Keep the whole-pack hit path, coalesce adjacent misses, and compare request counts for fragmented selections. Here the measured opportunity is 80% fewer bytes with two GETs either way. A production change would still need tests for corruption, bounded memory, fragmented misses and high request latency.

## Stale edits

The [read-set check](../../scripts/read_set.py) stayed clean after changing the unused `shots/beacon.ppm`. The warmed Lookout checkout needed only 15,275 metadata bytes. A same-size change to `textures/beacon.ppm` made the nine-file record stale and named just that texture. Watching the shot alone missed it. Checkout at the new pin fetched 801,721 bytes, including metadata. A competing replacement using the previous base returned conflict (exit 3) and left the winning head intact. Reopening the original pin restored the original bytes with zero GETs.

For a job, record the complete reviewed dependency set at its pin. Recheck it before accepting derived output and publish individual changes conditionally. A missing dependency declaration can leave a result stale even when conditional writes work correctly.
