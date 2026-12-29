# Two versions of a Blender lighthouse

| **Before** · main | **After** · tower |
| --- | --- |
| ![Red lighthouse and sailboat](../../docs/benchmarks/worldbuild-mac.main.png) | ![Raised blue lantern on the same headland](../../docs/benchmarks/worldbuild-mac.tower.png) |
| Original beacon | Taller blue beacon, same shot and headland |

Both pictures came from sparse checkouts rendered with the store removed. Each matched all **49,152 RGB pixels** of its full checkout. Changing just the linked beacon changed 6,364 pixels, including the shadow.

## Run on a Mac

From the repository root, use Python 3.10+, Blender 5.3 and a trusted native Astra FS helper. The opt-in test skips when either executable variable is absent. The optional output directory must be new.

```sh
work=$(mktemp -d)
BLENDER_BIN="/Applications/Blender.app/Contents/MacOS/Blender" \
DRIFT_BIN="/Applications/Astra FS.app/Contents/Helpers/drift" \
WORLDBUILD_OUTPUT="$work/images" \
python3 -IB tests/test_worldbuild.py > "$work/results.json"
```

The [generator](scene.py) creates a shot, two linked collections and a separate 28,224-quad ocean surface for wide shots. The [test](../../tests/test_worldbuild.py) forks `tower`, replaces only `kit/beacon.blend` and retries with the stale base. It requires conflict exit 3 and checks both heads. The source is then deleted.

At each pin a full checkout supplies the reference render and [dependency scan](../../scripts/blender_inputs.py). The test checks the exact three names and sends that report to the [planner](../../scripts/checkout_plan.py). Each sparse checkout must stay within 512 KiB of file data, 512 KiB of store reads and ten GETs. The test checks the selected file hashes and predicted traffic, removes the full trees and store, then renders each subset in a fresh offline Blender process. Blender uses factory settings, isolated user directories, disabled automatic scripts and one CPU render thread. Use this lab only with its generated files.

## Measured checkout traffic

[Recorded run](../../docs/benchmarks/worldbuild-mac.json) on Apple Silicon, Blender 5.3.0, Cycles CPU and the installed Astra FS 0.7.0 helper from `8b54e79`. Figures include checkout metadata and exclude dependency discovery, planning, publication and rendering.

| Revision | Full bytes | Selected bytes | Reduction | Logical GETs, full → selected |
| --- | ---: | ---: | ---: | ---: |
| main | 1,062,768 | 324,305 | 69.5% | 3 → 4 |
| tower | 1,164,810 | 324,940 | 72.1% | 4 → 5 |

Skipping the ocean saved bytes at the cost of one extra logical GET. A full pack can also contain an older version of an asset. The baseline full checkout is part of this proof, so the savings apply to subsequent checkouts with a known selection. This local directory-store test makes no network latency claim.

Two independent builds here yielded the same decoded RGB hashes at each revision. Blender save sizes and commit IDs varied. Compare decoded pixels within a run when changing platforms or Blender versions. For other scenes, review external inputs separately using the [asset workflow](../../docs/ASSETS.md).

## Send only the shot to a Git LFS agent

The [agent test](../../tests/test_worldbuild_lfs.py) runs both versions of the same scene through the [standalone Astra adapter](../../docs/git-lfs-testing.md). It needs Git and Git LFS in addition to Blender and the native helper.

```sh
BLENDER_BIN="/Applications/Blender.app/Contents/MacOS/Blender" \
DRIFT_BIN="/Applications/Astra FS.app/Contents/Helpers/drift" \
python3 -IB tests/test_worldbuild_lfs.py
```

**Fetch all reviewed inputs for the target commit.** Git LFS reuses objects that are already cached. In this job, narrowing the filter to the one changed file saved nothing on a warm workstation and left a fresh workstation unable to render.

The artist publishes four Blender files, then changes only `kit/beacon.blend` and publishes its new object. The test renders both editor revisions and checks the dependency scan at each. Git stores the pointers in a local bare origin. Astra stores five distinct objects. All clones use private Git configuration, file transport and `GIT_LFS_SKIP_SMUDGE=1`. The artist's working copy is removed before cloning.

In a configured clone at the selected commit, use the same filter for both revisions of this shot.

```sh
git lfs fetch --include="kit/beacon.blend,sets/headland.blend,shots/inlet.blend" origin "$(git rev-parse HEAD)"
git lfs checkout kit/beacon.blend sets/headland.blend shots/inlet.blend
```

### Updating the linked beacon

The warm workstation has checked out the first revision and switched to the second with smudging disabled. The test copies this state to compare two filters against identical caches. Each cold case starts from a separate pointer-only clone.

| Second revision | Fetch filter | LFS payload bytes | Native GETs | Native bytes read | Blender |
| --- | --- | ---: | ---: | ---: | --- |
| Warm | Three reviewed paths | 101,960 | 4 | 103,075 | Exact match |
| Warm | Changed beacon only | 101,960 | 4 | 103,075 | Exact match |
| Cold | Three reviewed paths | 323,909 | 12 | 326,939 | Exact match |
| Cold | Changed beacon only | 101,960 | 4 | 103,075 | Failed to open shot |

In the [paired run](../../docs/benchmarks/worldbuild-lfs-revisions.json), reusing the shot and headland saved 68.5% of native read bytes. Both warm filters fetched only the new beacon. On the cold changed-only clone, both Git LFS commands succeeded, but the headland and shot remained pointers. Blender rejected the shot's file format. A successful checkout alone cannot establish render readiness.

After fetching, the test deletes both stores, checks out the selected files and recovers the original commit from the warm cache. It then removes the clones and caches before rendering the exported files. All four successful exports matched their respective editor renders at all 49,152 pixels. The beacon edit changed 6,364 pixels.

### Direct checkout or Git LFS

For the first revision, direct Astra checkout with three `--only` paths read 324,325 bytes in four GETs. The filtered Git LFS fetch read 325,999 bytes in twelve GETs. Both delivered the same 323,362 file bytes and skipped the 738,468-byte ocean mesh. See also the [earlier single-revision measurement](../../docs/benchmarks/worldbuild-lfs.json).

Use LFS when the job needs Git history and standard pointers. It caches complete objects. The adapter resolves `main` and runs a verified `cat` for each missing object. Direct Astra checkout reads selected paths at one pin and can combine storage reads. The counters cover native `--stats` during checkout or fetch only. They exclude Git history, uploads, dependency scans and rendering. Local logical GETs do not predict network timing.
