# Media lab

Tide is an original, silent 1280 × 720 H.264 MP4. Its moving sun, layered hills, water and changing sky are drawn in [Python](../scripts/media_lab/scene.py). A seeded [temporal noise filter](https://ffmpeg.org/ffmpeg-filters.html#noise) adds fine grain so even a short clip contains substantial encoded picture data. The row of lights along the bottom shows the zero-based frame number in binary, least significant bit on the left.

See the [remote playback results and reproduction steps](CLOUD-VIDEO.md) for a complete agent-to-Mac run on Boat. The short sample below exercises the same player locally.

## Personal workspace preview

Run [sample.py](../scripts/media_lab/sample.py) with Python 3.10 or later and FFmpeg 5.1 or later with libx264. Give it an unused output path.

```sh
python3 scripts/media_lab/sample.py test-results/media-lab/Tide.mp4
```

The script writes just the silent 24-second movie. Sunset gives way to moonlight, three shooting stars and a turquoise dawn. This version omits grain and frame markers. It uses H.264 High Profile level 3.1, 1280 × 720 at 25 fps, faststart and one keyframe per second. The Mac test produced a 1.82 MiB file. Try seeking to 6.28, 13.76 and 23.96 seconds for distinct views. Only the MP4 is needed in the sample workspace.

## Generate the large fixture on the source host

Use Python 3.10 or later, FFmpeg 5.1 or later with [libx264](https://ffmpeg.org/ffmpeg-codecs.html#libx264_002c-libx264rgb) and ffprobe. No Python packages, fonts, downloads or GPU are needed. Use local storage with hard links and at least 2.2 GiB free for the default run. Allow additional storage for Astra publication and caches. The encoder uses four threads. Run from the checkout root.

```sh
python3 scripts/media_lab/test_media.py -v
lab=test-results/media-lab
python3 scripts/media_lab/generate.py "$lab/source/tide.mp4" \
    --manifest "$lab/proof.json" --mib 2048
python3 scripts/media_lab/verify.py "$lab/proof.json" "$lab/source/tide.mp4" --hash
```

`--mib` is the minimum number of MiB of coded slices. It defaults to 2048. For a quick check, use `--mib 32` and fresh filenames. The generator creates parent directories and refuses to overwrite either output. It adds about 6 MiB so the late keyframe itself starts beyond the requested minimum. It streams raw frames into FFmpeg, sets a [file size limit](https://ffmpeg.org/ffmpeg.html#Main-options) and checks the completed MP4 before linking it into place. It prints encode and total generation times as JSON. The proof omits wall-clock measurements so reruns can be compared on the same build. Use the proof from the actual source host. Encoder builds and CPU implementations can change bytes, frame counts and offsets.

## What the proof covers

- The generator checks that the [faststart](https://ffmpeg.org/ffmpeg-formats.html#Fragmentation) index `moov` precedes `mdat`. It verifies one H.264 stream, 8-bit YUV 4:2:0, BT.709, 25 fps, continuous timestamps and a keyframe every five frames (200 ms).
- It uses [ffprobe packet positions](https://ffmpeg.org/ffprobe.html#Main-options) to check that consecutive video packets cover the entire media payload. `file_bytes` covers the MP4, `packet_bytes` totals the packets and `video_bytes` counts only [AVC slice NAL units of types 1 and 5](https://ffmpeg.org/doxygen/trunk/h264_8h_source.html). The minimum excludes box headers, NAL length prefixes, supplemental information and filler.
- It decodes the entire movie sequentially with FFmpeg, collecting `start`, `middle`, `late` and `last` frames. It repeats each as an independent [input seek](https://ffmpeg.org/ffmpeg.html#Main-options) and checks the signal lights and SHA-256 of the decoded YUV planes. The late frame depends on the preceding keyframe. `keyframe_offset` and `packet_offset` are zero-based file offsets in bytes.
- The manifest records the file SHA-256, dimensions, timing, byte counts and frame references. Each reference includes a frame index, exact seconds, packet size, decoded hash, `center_rgb` and five more `patches`. RGB values are rounded channel means over 16 × 16 pixels centered at the given coordinates in the full-resolution image, with origin at top left.

## Check a pinned revision

Publish only `$lab/source` to a dedicated test branch or store. Retain the commit ID and copy the small proof JSON to the reader. For a mounted file, run the cold seek first and observe the mount or gateway counters separately.

```sh
python3 scripts/media_lab/verify.py "$lab/proof.json" "$mount/tide.mp4" --sample late
```

Omit `--sample` for all four seeks or repeat the flag to specify an order. `--hash` reads the entire movie, so reserve it for local checks or full restores. A successful seek establishes the decoded image. Use transfer counters to establish how much data the reader fetched.

## Compare the Mac playback proof

Build the helper in [Native video range playback](PLAYBACK.md). Set `pinned_url` to the gateway file URL for the exact commit and `lab` to the directory containing the transferred proof. Supply the helper's bearer token on standard input through the existing credential source. The example assumes that stdin is already connected to that source. The Python commands read only the manifest.

```sh
lab=test-results/media-lab
size=$(python3 -c 'import json, sys
print(json.load(open(sys.argv[1]))["file_bytes"])' "$lab/proof.json")
seconds=$(python3 -c 'import json, sys
samples = json.load(open(sys.argv[1]))["samples"]
print(next(s["seconds"] for s in samples if s["name"] == "late"))' "$lab/proof.json")
test-results/playback/playback-proof "$pinned_url" "$size" "$seconds" > "$lab/playback.json"
python3 scripts/media_lab/verify.py "$lab/proof.json" --playback "$lab/playback.json" --sample late
```

The verifier checks the file size, all reported frames and the presence of each named sample. It accepts 640 × 360 previews or 1280 × 720 images. The [AVAssetImageGenerator](https://developer.apple.com/documentation/avfoundation/creating-images-from-a-video-asset) request uses zero time tolerance on both sides. Both `requestedSeconds` and `actualSeconds` must be within 0.1 ms of the source frame time. The helper averages the center 8 × 8 pixels of the preview. For a full-size image, use the middle 16 × 16 starting at (632, 352). The `centerRGB` triplet may differ from FFmpeg's `center_rgb` by up to 24 levels per 8-bit channel for resampling and color conversion. This comparison checks timing and color. Adjacent frames can share a similar center color. Use the FFmpeg check for a pixel-exact comparison.

## Local measurement

On an arm64 Mac with Python 3.12.8 and FFmpeg 7.1.1, two default runs gave identical manifests and MP4 hashes. The encodes took 6.51 and 6.65 seconds. Generation including the sequential decode and four seeks took 14.80 and 14.96 seconds. These are local measurements. Measure Linux guest time separately.

| Check | Observed |
| --- | --- |
| MP4 size | 2,153,859,303 bytes |
| Coded slices | 2,153,811,184 bytes |
| Index and media offsets | 32 and 32,963 bytes |
| Duration | 3,648 frames over 145.92 seconds |
| Late seek | Frame 3,646 at 145.84 seconds |
| Late keyframe and sample offsets | 2,152,053,526 and 2,152,721,558 bytes |
| Late center RGB | FFmpeg (199, 97, 138), AVFoundation (209, 117, 156) |

A local AVFoundation file decode using the playback helper's thumbnail settings returned all four requested times exactly. The largest observed channel error was 21. This run used a local file and did not measure network traffic.
