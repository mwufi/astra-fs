# Review a private movie in Astra FS 0.7.2

A proxy is a second, lossy viewing copy. Share a link to the **original movie at the revision containing both files**. The Mac player opens its optional low-bitrate MP4 first. Reviewers can switch back to the original at the same time.

## Start on the editor or worker

Use the [agent kit](AGENT-KIT.md), Python 3.10+ and FFmpeg with the MOV demuxer, seekable `fd` input, libx264 and AAC. Run these blocks in one shell from the kit root. Set `ASTRA_URL` to the private HTTPS gateway, `ASTRA_TOKEN_FILE` to your own private token file (0600 or 0400) and `ASTRA_BRANCH` to an existing review branch. [Direct R2 grants](PRIVATE-R2.md) use a different client.

```sh
set -eu
umask 077
: "${ASTRA_BRANCH:?choose the review branch}"
movie=videos/shot.mp4
scratch=$(mktemp -d "${TMPDIR:-/tmp}/astra-review.XXXXXXXX")
python3 -IB scripts/astra.py access
base=$(python3 -IB scripts/astra.py head)
python3 -IB scripts/astra.py ls "$movie" --ref "$base"
```

Check the write branch, expiration, `videos` subtree (including `videos/.astra-previews`) and `max_upload` bytes **per file**. Save the base before work starts. [Every gateway reader](GATEWAY-AUTH.md) can read the original and history. For a proxy-only audience, publish a separate copy in a different workspace. Use trusted, self-contained media and private scratch space. Choose **one** route below.

## A. Publish a new render

Finish and close a regular local `render.mp4`. Use an empty destination in the listing above. Publishing can replace an existing file. The [publisher](VIDEO-PUBLISH.md) supports MOV, MP4 and M4V. It reads the full source, encodes locally, then publishes the unchanged original and companion in two conditional commits.

```sh
tip=$(python3 -IB scripts/astra_video.py render.mp4 "$movie" --base "$base")
```

The preview targets 1 Mbps H.264, up to 1280 × 720 (720 × 1280 portrait), with keyframes requested every second and optional 96 kbps stereo AAC. For the original alone, use `tip=$(python3 -IB scripts/astra.py push render.mp4 "$movie" --base "$base")` instead. To add the preview while the upload receipt is valid, run the publisher with the same base, branch, path, message, credential and source bytes.

## B. Add just a proxy to an existing movie

Derive the companion path from the **original’s** `content_id` at the saved base. Astra computes it from ordered chunk digests and lengths. A [Git LFS](GIT-LFS.md) pull retrieves whole objects. Neither the LFS object ID nor a commit ID names the proxy. The example stops if a companion exists. It downloads the **whole original** with a 3 GiB cap, then uploads only the proxy (650 kbps video target). Adjust the budget to your disk and transfer limits.

```sh
proxy=$(python3 -IB scripts/astra.py ls --ref "$base" | python3 -IB -c '
import json, re, sys
files = {e["path"]: e for e in json.load(sys.stdin)["entries"]}
source = files[sys.argv[1]]
digest = source.get("content_id", "")
if source["kind"] != "file" or not re.fullmatch("[0-9a-f]{64}", digest):
    sys.exit("Missing original content ID")
parent, sep, _ = sys.argv[1].rpartition("/")
path = f"{parent}{sep}.astra-previews/{digest}.mp4"
if path in files:
    sys.exit("Review the existing preview first")
print(path)' "$movie")
python3 -IB scripts/astra.py get "$movie" --ref "$base" \
  --max-bytes 3221225472 -o "$scratch/original.mp4"
ffmpeg -nostdin -v error -n -xerror -abort_on empty_output+empty_output_stream \
  -protocol_whitelist fd -f mov \
  -enable_drefs 0 -use_absolute_path 0 -i fd: -map 0:V:0 -map '0:a:0?' \
  -map_metadata -1 -map_metadata:s -1 -map_chapters -1 -fps_mode:v passthrough \
  -vf "scale=w='min(iw,960)':h='min(ih,540)':force_original_aspect_ratio=decrease:force_divisible_by=2" \
  -c:v libx264 -threads:v 1 -pix_fmt yuv420p -b:v 650k -maxrate:v 900k -bufsize:v 1800k \
  -force_key_frames:v 'expr:gte(t,n_forced)' -forced-idr 1 -sc_threshold 0 \
  -c:a aac -b:a 96k -ac 2 -movflags +faststart "$scratch/preview.mp4" < "$scratch/original.mp4"
tip=$(python3 -IB scripts/astra.py push "$scratch/preview.mp4" "$proxy" --base "$base")
```

## Check the handoff

```sh
python3 -IB scripts/astra.py ls videos --ref "$tip"
python3 -IB scripts/astra.py link "$movie" --ref "$tip" --at 1.25
```

Confirm a nonempty `videos/.astra-previews/<content_id>.mp4` beside the original in that revision. Changing the source bytes selects a different name. A trusted writer must check the actual pictures and audio because the name alone cannot prove a match. On exit 3, inspect `python3 -IB scripts/astra.py log` before retrying. The first commit can be visible alone. See [interrupted uploads](VIDEO-PUBLISH.md#recover-from-an-interruption).

Choose a time within the clip. Share the `astrafs://` link privately. It reveals the path, commit and time and grants no access. On the Mac, connect to that workspace, press **⌘L**, paste the link and choose **Open Version**. Switch **Preview** and **Original** to compare. **Download** on the original’s page saves the source.

Keep the master and remove the private copies in `$scratch` after review. Proxies can exceed the size of small sources, omit alternate tracks and subtitles, and misrepresent color or HDR.

To probe a movie of at least 4 KiB, read its first 4,096 bytes into a new file.

```sh
python3 -IB scripts/astra.py get "$movie" --ref "$tip" \
  --offset 0 --length 4096 --max-bytes 4096 -o "$scratch/header.bin"
```

A byte range is independent of playback time. Both encodes use `+faststart` to place the MP4 index near the front and request frequent keyframes to shorten decoding after seeks. The [player](PLAYBACK.md) requests ranges as needed. Buffering, verification and repeat seeks can read more, even the entire file. Without `--length`, the CLI requests through EOF, subject to `--max-bytes`.
