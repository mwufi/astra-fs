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
