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

The [agent test](../../tests/test_worldbuild_lfs.py) runs the same generated main scene through the [standalone Astra adapter](../../docs/git-lfs-testing.md). It needs Git and Git LFS in addition to Blender and the native helper.

```sh
BLENDER_BIN="/Applications/Blender.app/Contents/MacOS/Blender" \
DRIFT_BIN="/Applications/Astra FS.app/Contents/Helpers/drift" \
python3 -IB tests/test_worldbuild_lfs.py
```

The artist publishes four complete Blender files to a private Astra directory store. A separate local bare Git origin holds the attributes and pointers. Git uses an isolated home and file transport only. The test deletes the artist's working copy and cache before cloning with `GIT_LFS_SKIP_SMUDGE=1`.

The agent starts with four pointers. The artist's dependency scan supplies the reviewed names. These commands fetch and materialize the selected files in the configured clone.

```sh
git lfs fetch --include="kit/beacon.blend,sets/headland.blend,shots/inlet.blend" origin "$(git rev-parse HEAD)"
git lfs checkout kit/beacon.blend sets/headland.blend shots/inlet.blend
```

The test removes both stores **between** those commands. It verifies that only three SHA-256 objects reached the agent cache and that the offshore file remains a pointer. It then removes the pointer and Git metadata, including the cache. A fresh offline Blender process renders the three remaining files. All 49,152 decoded pixels matched the artist's full scene and the main image above.

[Measured on the same files](../../docs/benchmarks/worldbuild-lfs.json) with Astra FS 0.7.1 and Git LFS 3.8.1, both paths delivered 323,346 bytes of selected files and skipped the 738,465-byte ocean mesh.

| Cold operation | Native logical GETs | Native bytes read |
| --- | ---: | ---: |
| Direct Astra checkout with three `--only` paths | 4 | 324,308 |
| Filtered Git LFS fetch through Astra | 12 | 326,994 |

Use LFS when the job needs Git history and standard pointers. It retrieves complete objects into a local LFS cache. The adapter resolved `main` and ran a verified `cat` separately for each object. Direct Astra checkout reads all selected paths at one pin and can combine storage reads. Here it saved eight GETs and 2,686 bytes. The test measures native `--stats` during checkout and fetch only. It excludes Git history, uploads, input discovery and rendering. Local logical GETs do not predict network timing.
