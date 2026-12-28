# Sparse Blender workspaces

**Start with a pinned mount for discovery.** A lighting agent may need a shot, two linked libraries and a few textures. A thumbnail agent may only read the start of one file. Let Blender see the authorized directory tree, fetch verified ranges on demand, then use measured dependencies to warm or export the files for a specific job.

See [the measured reads, saves and offline render](../ASSETS.md) for the generated Blender 5.3.1 fixtures.

## What Blender reads

These findings describe Blender 5.2.0 source. They do not predict a byte count for a particular scene.

| Operation | Consequence for Astra FS |
| --- | --- |
| Extract an embedded preview | Blender has a [dedicated thumbnail reader](https://github.com/blender/blender/blob/v5.2.0/source/blender/blenloader/intern/readfile.cc#L1413-L1435). A preview can be absent. Opening the scene to generate one exercises a different workload. |
| Open a scene or library | The native reader [walks block headers to find the DNA schema](https://github.com/blender/blender/blob/v5.2.0/source/blender/blenloader/intern/readfile.cc#L871-L896). On seekable input it can [defer eligible DATA bodies](https://github.com/blender/blender/blob/v5.2.0/source/blender/blenloader/intern/readfile.cc#L608-L631). Reconstructing a scene can still touch most of the file. |
| Read a compressed scene | Blender’s [Zstandard writer](https://github.com/blender/blender/blob/v5.2.0/source/blender/blenloader/intern/writefile.cc#L336-L375) emits a seek table. The [reader](https://github.com/blender/blender/blob/v5.2.0/source/blender/blenlib/intern/filereader_zstd.cc#L49-L325) checks the tail, decodes whole compression frames and falls back to streaming without an index. Blender blocks, compression frames and Astra’s 128 KiB verification frames have independent boundaries. |
| Use a shared material | [Link](https://docs.blender.org/manual/en/5.2/files/linked_libraries/link_append.html) retains a library dependency. Append copies selected data locally, but nested links and external image paths can survive. [Packing](https://docs.blender.org/manual/en/5.2/files/blend/packed_data.html) embeds eligible resources, with a separate option for linked libraries. A packed texture loses its independent checkout path. |

## Where selection saves work

* **Composition.** [OpenUSD payloads](https://openusd.org/release/glossary.html#usdglossary-payload) let a client open a stage with `LoadNone` and load selected subtrees. Ordinary references are traversed during composition. USD also defines [publish-time payload dependencies](https://openusd.org/release/glossary.html#usdglossary-assetinfo). Borrow the manifest pattern for shots and libraries. A filesystem alone cannot tell Blender which objects to instantiate.
* **Textures.** [UDIM and UVTILE](https://docs.blender.org/manual/en/4.4/modeling/meshes/uv/workflows/udims.html) can split one texture set across many files. Inside a file, [OpenEXR offset tables](https://openexr.com/en/latest/OpenEXRFileLayout.html#component-four-offset-tables) support addressing individual tiles or scanline blocks. Measure actual decoder requests before assuming a cropped render saves I/O.
* **Time samples.** [Blender’s Alembic cache controls](https://docs.blender.org/manual/en/3.3/modeling/modifiers/modify/mesh_sequence_cache.html) support archives, sequences, overrides and frame offsets. Map scene time, including shutter samples, to cache time. For VDB sequences, start with frame selection. [OpenVDB 13.2](https://www.openvdb.org/documentation/doxygen/changes.html) removed core delayed loading. Record the library version before assuming sparse voxel storage implies sparse reads.

## Try the read-only scanner

Use [`scripts/blender_inputs.py`](../../scripts/blender_inputs.py) with Python 3.13 and `bpy` 5.3.1 in a disposable, unprivileged worker. Mount only a pinned export and trusted code read-only. Give it temporary scratch space, no credentials and no network. **Blender follows library links before the scanner can check their paths.** The worker provides containment. Scene scripts and UI loading are disabled.

```sh
python3 -I -B scripts/blender_inputs.py /export shots/010/shot.blend --commit "$pin" > /tmp/inputs.json
python3 -I -B tests/blender_inputs.py
```

`paths` includes the entry, present relative libraries and ordinary external image files. Inspect `dependencies` and `issues` before using them. An indirect library’s `linked_from` identifies its parent. Blender rebases its file path to the entry, while a texture’s `owner` gives the library used to resolve `//`. The optional `claimed_commit` records the operator’s pin without validating it.

Exit 3 signals review, including missing files, escapes, ambiguous paths and unsupported sequences, tiles or multiview images. Exit 1 signals an entry or load error. Exit 0 means the scan raised no flags. `offline_verified` is always false. The [generated test](../../tests/blender_inputs.py) reopens a relocated subset with nested libraries and a packed image. The [render regression](../../tests/blender_render.py) verifies one scene with a linked model and external texture after the store is detached. Other projects, caches and dynamic dependencies still need their own checks.

## Proposed dependency manifest

1. At ingest, use a complete, read-only pinned input in an isolated worker with no host credentials or network access. Set [`--factory-startup --disable-autoexec`](https://docs.blender.org/manual/en/5.2/advanced/command_line/arguments.html) before loading the scene. Run only the controlled extractor. Flag jobs requiring scripts for separate review.
2. Record commit, entry scene, Blender build, renderer, view layer, frame range and extractor version. Use [`bpy.data.file_path_map(include_libraries=True)`](https://docs.blender.org/api/5.2/bpy.types.BlendData.html#bpy.types.BlendData.file_path_map) where available. [`bpy.utils.blend_paths(absolute=True, packed=False, local=False)`](https://github.com/blender/blender/blob/v5.2.0/source/blender/python/intern/bpy.cc#L108-L167) gives a flat cross-check. For tile and frame expansion, use a read-only [`file_path_foreach`](https://docs.blender.org/api/5.2/bpy.types.BlendData.html#bpy.types.BlendData.file_path_foreach) callback returning `None` and inspect [`is_expanded`](https://docs.blender.org/api/current/bpy.types.BlendDataPathMeta.html#bpy.types.BlendDataPathMeta.is_expanded) where supported. These APIs need a loaded project. [Blender Asset Tracer](https://pypi.org/project/blender-asset-tracer/2.2.0/) documents sequence and simulation-cache omissions in Blender 5.1.0.
3. Follow nested libraries, material node groups and world images with cycle detection. Keep owner, raw path, kind, resolved snapshot path and status (external, packed, missing or unsupported). Resolve `//` against the [owning library](https://github.com/blender/blender/blob/v5.2.0/scripts/modules/bpy/path.py#L43-L80). Expand tiles and sequences against the snapshot index. Reject escapes through symlinks, unmapped host paths and external URLs. Separate outputs from inputs.
4. Use the list as a hint on the [pinned range reader](../STREAM.md). Allow authorized misses to fetch verified data. Never synthesize zeros. For offline work, require resolved inputs and preserve layout with repeated [`checkout --only`](../../README.md) selections. Publish only explicit edits via [`apply`](../APPLY.md). A full push of a partial tree can delete omitted files.

## Proposed acceptance tests

Compare full local input, cold and warm mounts, and an isolated offline export at the same commit. Cross indexed compression on/off with linked, appended and packed variants. Exercise preview, scene open, one material edit and a deterministic CPU render across a cache-frame boundary. Include an unused large library, a missing tile and a library-relative texture.

Require matching evaluated scene data and decoded pixels against the full reference, explicit missing-input diagnostics and no changes outside the edit set. Record application reads, remote bytes and request count, peak memory, time to first frame and uploaded bytes after save. Separate [logical reader counters](../STREAM.md) from network measurements. Repeat with pack prefetch enabled to quantify extra transfer.
