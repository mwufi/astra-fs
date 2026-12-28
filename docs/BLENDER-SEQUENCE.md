# A three-frame offline Blender job

Run the [optional regression](../tests/blender_sequence.py) from the source tree in an isolated Linux worker with FUSE 3, Python 3.13, Blender’s `bpy` 5.3.1, NumPy and mfusepy. Use the [same environment as the single-frame test](ASSETS.md#reproduce-the-measurements). The example generates its own files in a temporary directory. It needs no credentials, external data or network access.

```sh
python3 -I -B tests/blender_sequence.py ./drift
```

The [single-frame fixture](../tests/blender_render.py) supplies a sphere in a linked library. The example animates its material with five different PNGs. A generated `render-job.json` alongside the scene declares frames 101–103, their expected texture paths, the renderer settings and file digests. The shot and library have different base directories.

| Check | Required outcome |
| --- | --- |
| Discovery | A read-only mount reports the same pin as the push. The [scanner](../scripts/blender_inputs.py) identifies the sequence, marks it unsupported and exits 3. |
| Readiness | One checkout omits the image for frame 103. Another check puts the first image under the final filename. Both fail before rendering offline. |
| Selection | A fresh checkout contains the job, shot, model and three requested PNGs. The two later images and two unused textures stay out. All selected files match their expected digests. |
| Offline rendering | With the source and store removed and the mount closed, a fresh Blender process renders the selected files. All three 64 × 64 frames must match the corresponding full-project RGB buffers exactly. |

The [0.5 run](benchmarks/blender-sequence-05.json) and [0.4 run](benchmarks/blender-sequence-04.json) each matched 12,288 pixels across three distinct frames. The sparse job selected six files and omitted four. Both a missing final texture and an incorrect image at that path were rejected. The JSON output separates declared inputs, scanner warnings, rejected exports, evaluated paths and pixel results. After setting each scene frame, the test queries the image node on the **evaluated object**. In this fixture the original node kept reporting frame zero. A color check and three distinct pixel digests guard against a frozen texture.

This check covers one operator-declared job. It does not infer a complete dependency list for arbitrary scenes, retimed sequences, motion blur or simulation caches. Rendering more frames requires a new declaration and another verification.
