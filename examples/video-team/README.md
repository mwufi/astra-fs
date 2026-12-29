# Review a shared movie while an editor publishes a cut

Keep the reviewer's movie at an immutable commit. Give the editor a separate branch and merge only the reviewed project and insert. A branch isolates writes. Anyone with read access to the whole store can still see it.

## Replay the lab

From the repository root, use Python 3.10+, the native Astra FS helper, FFmpeg and ffprobe. With either tool or `DRIFT_BIN` unavailable, the [test](../../tests/test_video_team.py) reports a skip.

```sh
DRIFT_BIN="/Applications/Astra FS.app/Contents/Helpers/drift" \
  python3 -IB tests/test_video_team.py -v
```

The test generates two silent RGB24 MOVs and a small illustrative JSON playlist in a temporary directory. It runs local Blood commands and FFmpeg, uses no mounts or cloud services, and deletes the fixture afterward. The JSON is specific to this example. No editing application or proprietary project format was tested.

## Handoff between editor and reviewer

1. **Pin the review.** Resolve `base=$(drift head main)` once. Keep one [native reader](../../docs/STREAM.md) open with `drift --stats serve "$base"`. The test uses ffprobe packet positions for frames 4 and 37 of `共享 素材/海岸 01.mov`. Each 691,200-byte packet matches the corresponding decoded frame. The reviewer first requests frame 37.
2. **Stage the cut.** Run `drift fork "$base" editor-a`. On that branch, [apply a create operation](../../docs/APPLY.md) for `共享 素材/片头 02.mov` against the base, then `replace` the project using the returned asset commit as the next base. Publishing in that order keeps the new clip available when the playlist begins referencing it. Record the project commit as `tip`.
3. **Advance the shared movie independently.** The lab changes 32 RGB pixels in each sampled frame on `main`. The old reader repeats frame 37 across this commit. A fixed-size pixel patch works here because the generated movie is uncompressed, with known sample positions. This procedure is unsuitable for compressed footage.
4. **Review exact paths.** A project-only grant rejects the whole proposal with status `outside-scope` and leaves the target unchanged. Review both files, then use the same two grants and immutable IDs for preview and publication. The coordinator runs the following Bash commands with a configured `DRIFT_STORE` and the editor's recorded `tip`.

```bash
set -eu
current=$(drift head main)
project='剪辑 工程/短片 01.json'
insert='共享 素材/片头 02.mov'
proposal=(merge "$tip" --base "$current" --allow-path "$project" --allow-path "$insert")
drift "${proposal[@]}" --dry-run
# After reviewing the clean preview and the two proposed files
merged=$(drift "${proposal[@]}")
drift diff "$current" "$merged" --json
```

The merge keeps the independent movie correction. The test checks both parents and the exact two-path diff. A stale project replacement based on `current` exits 3 and leaves both heads intact. On a real conflict, inspect the new head and review the change again before publishing.

## Evidence

[Recorded run](result-mac.json) with Astra FS 0.7.2 and FFmpeg 7.1.1 on Apple Silicon. The 48-frame source was 33,178,529 bytes. Frame numbers start at zero.

| Reader | Requests in order | Logical GETs | Bytes read including metadata |
| --- | --- | ---: | ---: |
| Original pin, kept open across publication | 37, 37, 4, 37 | 5 | 1,595,815 |
| Original pin, independent control | 4, 37 | 5 | 1,595,815 |
| New reader at merged pin | 4, 37 | 7 | 1,596,516 |

The live reader first requested frame 4 **after** the merge and still received its original bytes. Both repeated requests for frame 37 added zero storage reads compared with the control. The new reader saw both corrections and every other byte of those samples stayed unchanged.

With `DRIFT_PATCH_RECEIPT=1`, the test recomputes the patch binding from the request, commit and pinned file metadata. It checks the ordered chunk content ID and verifies the pack counters against both indexes. Changing 192 bytes read 262,144 pack bytes across two GETs and wrote 262,144 pack bytes in one PUT. Native `--stats` also counts metadata. The reader table excludes mutation and validation commands. These are logical operations on a directory store. Commit IDs, timestamps and metadata sizes vary between runs.
