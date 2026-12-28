# Publish a movie and a lower-bandwidth preview

Run [`astra_video.py`](../scripts/astra_video.py) on the worker that produced the movie. It preserves the original file byte for byte and publishes a second, seekable H.264 MP4. The preview lets a viewer inspect a segment at a lower bitrate. Keep the original for color, effects and final delivery.

## Publish from an agent

Keep `astra_video.py` beside [`astra.py`](../scripts/astra.py). Use Python 3.10+ and FFmpeg with libx264, AAC and the [seekable fd input protocol](https://manpages.ubuntu.com/manpages/noble/man1/ffmpeg-protocols.1.html). Tested builds include Ubuntu 24.04's FFmpeg 6.1.1 and macOS FFmpeg 7.1.1. The [gateway](GATEWAY.md) must report `content_id` for regular files. Use a [worker credential](GATEWAY-AUTH.md) that can write to the movie's directory, including its hidden preview directory.

For an existing `daily-render` branch with a `videos` grant, record the base **before rendering**. Keep it in the job record for retries.

```sh
set -eu
export ASTRA_URL=https://astra.internal.example:8443
export ASTRA_TOKEN_FILE=/run/secrets/render-01.token
export ASTRA_BRANCH=daily-render
python3 scripts/astra.py access
base=$(python3 scripts/astra.py head)

# Finish writing and close the local source before publication.
tip=$(python3 scripts/astra_video.py render.mp4 videos/shot-01.mp4 \
    --base "$base" -m "Render shot 01")
python3 scripts/astra.py ls videos --ref "$tip"
```

For a [metadata clone](CLOUD-CLI.md#keep-the-write-tied-to-the-inputs), use `--base-from DIR` in place of `--base ID`. The optional `-b BRANCH` overrides `ASTRA_BRANCH`. Only the final commit ID goes to stdout. Progress, including the original's commit ID, goes to stderr. Open the final revision in the Mac app so it can see both files.

To review a specific moment, send the viewer a link made with the **original path and final commit**. Pick a time within the movie.

```sh
python3 scripts/astra.py link videos/shot-01.mp4 --ref "$tip" --at 12.50
```

The viewer needs access to the same gateway in Astra FS. The link includes the path, revision and seek time. It grants no access by itself. The app can switch between Preview and Original at the current time.

The second path is `videos/.astra-previews/<content_id>.mp4`. For a root-level original it is `.astra-previews/<content_id>.mp4`. The gateway computes this ID from the original's ordered chunk digests and lengths. Replacing a movie with different bytes selects a different preview path. Earlier previews remain in the snapshot unless removed separately. A content-derived name helps pair the files. A writer with access to the directory can replace the preview, so use trusted publishers.

## Review both files before publishing to main

On a trusted Linux host, point native `./drift` at the gateway's store via `DRIFT_STORE`. Keep storage credentials off the worker. Give the worker write access only to its job branch. A review branch isolates writes. [Every gateway reader](GATEWAY-AUTH.md) can still read it.

Use the saved main commit from before the job as `base` and the final commit printed by `astra_video.py` as `tip`. Check that the two single-parent commits run from `base` to the original to `tip`. Use [merge](WORKFLOWS.md#integrate-a-group-in-one-publication) here because `integrate` requires a direct child of the base.

```bash
set -eu
[[ $base =~ ^[0-9a-f]{64}$ && $tip =~ ^[0-9a-f]{64}$ ]]
./drift log "$tip" -n 2 --json
./drift diff "$base" "$tip" --json
./drift fork "$base" review-shot-01
stage=(merge "$tip" -b review-shot-01 --base "$base" --allow-path videos)
./drift "${stage[@]}" --dry-run
candidate=$(./drift "${stage[@]}")
./drift diff "$base" "$candidate" --json
delta=$(./drift diff "$tip" "$candidate" --json)
test "$delta" = '[]'
./drift verify "$candidate" --history
printf 'Review %s\n' "$candidate"
```

The first publication into an empty tree adds exactly `videos`, `videos/shot-01.mp4`, `videos/.astra-previews` and `videos/.astra-previews/<content_id>.mp4`. The grant covers **all** descendants. Reject any unexpected change. If both directories already exist, narrow the grant to two repeated `--allow-path` flags naming the exact files. A file grant alone cannot create its parent.

Use a viewer credential with `python3 scripts/astra.py ls videos --ref "$candidate"` to match the original's `content_id` to the preview name. Review both streams at that candidate in the Mac app. Native verification reads the full history on the trusted host. Record the tested ID and approval outside the worker's workspace.

Only after approval, [promote the recorded ID](WORKFLOWS.md#publish-an-exact-tested-id). If main advanced, exit 3 leaves it intact. Stage and review again from the new base.

```sh
set -eu
./drift promote "$candidate" -b main --base "$base" --dry-run
./drift promote "$candidate" -b main --base "$base"
```

Run `DRIFT_BIN="$PWD/drift" python3 tests/test_astra_cli.py AgentClient.test_native_review_of_two_commit_video` for the native loopback regression with small fixture files.

## Recover from an interruption

The worker encodes to a private temporary file and checks the source for changes. It then uses two independently conditional publications. The first publishes the original against the requested base. The second uses the original commit as its base. Readers can see a short interval with only the original.

- If the original is already published through `astra.py push`, supply the same branch, base, path, message, source bytes and credential to `astra_video.py`. While the receipt is retained, the gateway returns the original commit and only the preview needs uploading.
- To resume after either step, repeat the exact command with the saved base, the same agent kit and the same encoder build. The worker re-encodes and hashes locally. The gateway resumes matching uploads or returns existing receipts. Both staging and receipts expire after 24 hours of inactivity. A change in MP4 layout, FFmpeg build or hardware can change output bytes.
- On a conflict, exit code 3, inspect `python3 scripts/astra.py log` and the original ID printed on stderr. A competing commit stays in place. Check the current tree and choose the intended source revision before starting a new publication. An expired receipt or changed grant can also require review.

## Encoding and resource limits

Use a trusted, finished, self-contained MOV, MP4 or M4V with a regular video stream. The script opens a local regular file without following a final symlink. It passes that descriptor to FFmpeg, restricts input to the MOV demuxer and `fd` protocol, and disables [external track references](https://ffmpeg.org/ffmpeg-formats.html#mov_002fmp4_002f3gp). It rejects playlists and remote URLs. Run untrusted decoders in a separate sandbox.

The encoder keeps the frame cadence and fits the displayed image inside 1280 × 720 for landscape or 720 × 1280 for portrait, preserving aspect ratio and avoiding upscaling. It encodes 8-bit YUV 4:2:0 H.264 with a 1 Mbps target and a 1.4 Mbps rate-control ceiling, requests [keyframes at one-second intervals](https://ffmpeg.org/ffmpeg.html#Advanced-Video-options), and moves the index to the front with [faststart](https://ffmpeg.org/ffmpeg-formats.html#Fragmentation). If present, the first audio stream becomes 96 kbps stereo AAC. Silent files stay silent. Alternate tracks, subtitles and chapters are omitted. This viewing copy is lossy and has no HDR tone-mapping step.

For previews with audio, FFmpeg groups each track’s packets into roughly four-second runs using [`-chunk_duration 4000000`](https://ffmpeg.org/ffmpeg-formats.html#Format-Options). This lets a player read ahead in the AAC track with fewer requests for intervening video. It keeps the one-second keyframes. The player may still buffer farther ahead or request the same range twice.

The agent needs CPU time, temporary disk space for the preview and bandwidth to upload both files. For example, a local [Tide fixture](MEDIA-LAB.md) of 2,153,859,303 bytes produced an 18,744,015-byte preview on an arm64 Mac with FFmpeg 7.1.1. Two encodes took about 22.5 seconds each and had identical SHA-256 digests. The preview retained 3,648 frames at 1280 × 720 and 25 fps. Seeking to 145.84 seconds decoded the expected frame ID 3,646. Those numbers describe this synthetic movie. Actual transfer at a seek depends on keyframe placement, requested duration and player buffering.

Run `python3 tests/test_astra_video.py` with FFmpeg and ffprobe to test the real publisher and a temporary loopback gateway. Set `DRIFT_BIN` to a built Linux binary for the native Blood backend. The default test uses the Python reference codec.
