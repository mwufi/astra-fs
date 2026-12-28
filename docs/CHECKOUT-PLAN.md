# Preview a pinned checkout

[checkout_plan.py](../scripts/checkout_plan.py) estimates the cold cost of exporting complete regular files with the Linux Astra FS 0.4.0 CLI. It uses Python 3.11+ and the standard library. A preview reads metadata and creates no checkout. Trust the executable, the store configuration and the full commit ID independently.

## Select files

Set `DRIFT_STORE` or pass `--store`. Resolve the approved branch once, then keep the ID for review and extraction.

```sh
pin=$(./drift head main)
python3 scripts/checkout_plan.py --bin ./drift "$pin" \
  --only shot.blend --only tiles/Terrain_03.blend
```

For a reviewed [Blender scanner report](ASSETS.md#discover-export-and-verify), use `--blender-inputs reviewed.json`. Add distinct files with `--only` if necessary. The report must claim the same pin, contain no issues, and list exactly the scene and resolved external dependencies. The planner checks library ownership and relative paths. Packed images add no separate file. A scanner report is an operator claim. Review it before use and verify the exported scene offline.

## Approve the cost

Repeat the selection with `--checkout`, an absent destination under an existing trusted parent and three inclusive limits. These sample limits allow 32 MiB of output and 24 MiB of logical reads across 16 GETs.

```sh
python3 scripts/checkout_plan.py --bin ./drift "$pin" \
  --only shot.blend --only tiles/Terrain_03.blend \
  --checkout ./shot-export \
  --max-logical-bytes 33554432 --max-get-bytes 25165824 --max-gets 16
```

| JSON field | Meaning |
| --- | --- |
| `logical_bytes` | Sum of file sizes, including every copy. Excludes directory and allocation overhead. |
| `metadata` | Measured descriptor and page GETs for the root, ancestors and selected files. Preview uses `stat` with a fresh private temporary cache to count shared pages once. |
| `payload` | Estimated physical bytes and GETs. The [0.4 reader](../read.blood) merges adjacent and overlapping spans per pack, counts repeated spans once and fetches the whole pack at half coverage or more. |
| `cold_total` | Metadata plus payload for one checkout. Both GET limits apply to this total. |
| `actual` | Native `--stats` GET counters after extraction. The tool checks these against the estimate and the returned ID against the pin. |

**Planning costs extra.** Every invocation plans first, including a rejected checkout. An approved invocation reads metadata again during extraction with the disk cache disabled. Add `metadata` to `cold_total` for the estimated combined reads of that invocation. GETs and bytes are logical engine counters. Retries, network overhead and service charges fall outside these limits. Use separate provider controls for a hard spending cap.

Exit 0 means `preview` or `checked_out`. Exit 3 means a limit was exceeded and extraction never started. Exit 4 means the completed checkout disagreed with the plan. On a mismatch or native checkout failure, inspect `destination_exists` before retrying. The tool leaves any surviving destination for inspection. Other input and command errors exit 1 or 2. Never push a partial export as a complete workspace. Use [apply](APPLY.md) for edited paths.

## Limits and tests

Select 1–128 distinct, literal relative paths with at most 64 KiB of UTF-8 names and 256 entries including ancestors and root. Directories, links, traversal, ambiguous components, glob syntax and overlong Linux names are rejected. Use `--only=--help` for a file named `--help`. Only lowercase 64-digit hex commit IDs are accepted. Reports are limited to 1 MiB. Planning stops after a metadata request takes the cumulative total above 64 MiB. The metadata estimate assumes successful temporary cache writes.

Run `python3 tests/checkout_plan.py ./drift` against generated assets. The [Blender integration](../tests/blender_render.py) also compares a full render with the detached export.
