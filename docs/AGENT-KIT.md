# Astra FS for cloud agents

Use Python 3.10+ on Linux or macOS. The client uses the standard library. Keep all three scripts in the same trusted directory. The publisher also needs FFmpeg with the fd protocol, MOV demuxer, libx264 and AAC. The kit contains no secrets or service address.

## Connect

Verify the archive digest through your release channel before extracting it. On Linux check `sha256sum -c SHA256SUMS` in the unpacked kit. Use `shasum -a 256 -c SHA256SUMS` on macOS. Check `REVISION` against the operator's build.

The operator supplies the HTTPS origin, a private token file and a branch. The examples assume an existing `render-42` branch with permission to publish under `videos`. If using **Copy agent setup** in the Mac app, paste that first, then set the agent’s token path. Use the agent’s own tunnel endpoint for a private tunnel. A Mac loopback address does not reach another machine.

```sh
set -eu
export ASTRA_URL=https://astra.internal.example:8443
export ASTRA_TOKEN_FILE=/run/secrets/render-42.token
export ASTRA_BRANCH=render-42
python3 -IB scripts/astra.py access
```

The token file must belong to the worker account, mode 0400 or 0600. The token can read every branch and prior version in this workspace. The operator limits writes, expiration and upload sizes. Give each worker its own credential. Never give a worker a viewer token or storage keys.

If the branch is new and the operator explicitly granted permission to create it, run `python3 -IB scripts/astra.py fork "$ASTRA_BRANCH" --base "$(python3 -IB scripts/astra.py head main)"` once.

## Share a live folder

Use a dedicated directory for ordinary files you want to edit on both machines. The first run creates the working directory and records a baseline. Remove `--once` to keep syncing. The example skips downloads above 32 MiB. Use the range reader for those files. Deletions of tracked files propagate both ways. See the [sync guide](SYNC.md) for conflicts and ignored names.

If sync stops mid-upload, keep the folder and its private state intact. Follow the [recovery guide](SYNC-RECOVERY.md) before retrying.

```sh
python3 -IB scripts/astra_sync.py job-videos --branch "$ASTRA_BRANCH" --subtree videos \
    --max-file-bytes 33554432 --once
```

## Pin inputs before rendering

```sh
python3 -IB scripts/astra.py clone job
# Optional example for a job with a scene description.
# python3 -IB scripts/astra.py pull job --only scenes/shot.json --max-bytes 1048576
```

The clone starts with metadata. Each pull fetches only the selected files from that pinned version. Use a new private directory per job. Retain the original clone for retries.

## Hand off a specific moment

Finish and close a self-contained `render.mp4` first. The next command publishes the original, then a smaller streaming copy. It prints the final commit ID. Choose a time inside the movie.

```sh
tip=$(python3 -IB scripts/astra_video.py render.mp4 videos/shot.mp4 --base-from job)
python3 -IB scripts/astra.py link videos/shot.mp4 --ref "$tip" --at 12.50
```

Send the resulting link to an authorized reviewer. In the Mac app, connect to the same workspace, press **⌘L**, paste the link and choose **Open Version**. A link includes the path, commit and optional timestamp. The reviewer needs independent access. The player can switch qualities without changing the time.

For a single file without a viewing copy, use the following command in place of the video publisher.

```sh
tip=$(python3 -IB scripts/astra.py push render.mp4 videos/shot.mp4 --base-from job)
```

Retain the source until the reviewer checks the published version. To resume an interrupted transfer, repeat the same command with identical files, clone, credential, message and encoder. If another writer changed the branch, exit code 3 signals a conflict. Inspect the history with `python3 -IB scripts/astra.py log`. Confirm the intended inputs before rendering against a new version.

## Rename and replace in one commit

If an agent has finished editing a published file, it can replace the bytes and change the name together. This example assumes the branch contains `videos/rough.mp4` and the destination is free. Pin the branch before making the edit. Both paths need write permission.

```sh
python3 -IB scripts/astra.py clone edit-job
# Complete the local edit in final.mp4 before publishing.
tip=$(python3 -IB scripts/astra.py push final.mp4 videos/final.mp4 \
    --move-from videos/rough.mp4 --base-from edit-job)
python3 -IB scripts/astra.py link videos/final.mp4 --ref "$tip" --at 12.50
```

The old name and contents remain available at the previous revision. The local file and clone stay in place. For a lost reply, retry with the same clone and unchanged file. Replacing the original can require generating a new viewing copy.

## Fetch a bounded excerpt

For a source with at least 1 MiB, fetch just its first MiB to a new local file. The excerpt can be useful to inspect headers. A timestamp seek also needs the movie index and nearby keyframe.

```sh
python3 -IB scripts/astra.py get videos/shot.mp4 --ref "$tip" \
    --offset 0 --length 1048576 --max-bytes 1048576 -o header.bin
```
