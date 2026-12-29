# Publish and read files from a cloud agent

Copy [`scripts/astra.py`](../scripts/astra.py) to a trusted Linux or macOS worker with Python 3.10 or newer. That one file is the client. It uses the Python standard library, a gateway origin and a private token. The gateway runs the Blood engine and holds the storage credentials.

## Publish a render

Use a gateway with an initialized `main` branch and a [time-limited grant](GATEWAY-AUTH.md) for `daily-render` and its `videos` subtree. The first run below requires permission to create that branch. Set the URL to the HTTPS origin of your gateway, or the loopback end of a private SSH tunnel. Use your secret manager to supply a regular file owned by the worker with mode 0600 or 0400.

```sh
set -eu
client="$PWD/scripts/astra.py"
export ASTRA_URL=https://astra.internal.example:8443
export ASTRA_TOKEN_FILE=/run/secrets/render-01.token

python3 "$client" access
base=$(python3 "$client" head main)
python3 "$client" fork daily-render --base "$base"
export ASTRA_BRANCH=daily-render
tip=$(python3 "$client" push render.mp4 videos/shot-01.mp4 \
    --base "$base" -m "Render shot 01")
printf 'Published %s\n' "$tip"
python3 "$client" ls videos --ref "$tip"
```

For an existing branch, start with `base=$(python3 "$client" head daily-render)` and skip the fork. Pin the base **before** starting the job. Save it alongside the job configuration. Publishing creates missing parent directories within the grant and adds or replaces one regular file in a single commit. Other paths retain their versions. An agent with no storage credentials can submit the resulting ID for [review and promotion](WORKFLOWS.md).

Check `access` before a long render. It reports the write branch, subtree, fork permission, expiration and maximum upload size in bytes. A null branch means read-only. Every valid gateway token can read this workspace's history and files. Use a separate workspace for information the agent must never read. Give a viewer the commit ID and path.

For a movie with a second, lower-bitrate quality, run [the video publisher](VIDEO-PUBLISH.md) in place of the single-file push. Hand off the original file path and the final commit. A [Mac viewer](MAC.md) can open the resulting link with ⌘L. The link contains the path, time and revision. It cannot set the server address or grant access.

```sh
python3 "$client" link videos/shot-01.mp4 --ref "$tip" --at 12.50
```

## Read a segment or select inputs

`get` accepts a byte offset and count. This example requests one MiB near the end of a 2 GB movie. Its output is a binary excerpt. Playback at a time in seconds also requires the container index, nearby keyframe and decoder. The Mac player handles those requests.

```sh
python3 "$client" meter
python3 "$client" get videos/shot-01.mp4 --ref "$tip" \
    --offset 1900000000 --length 1048576 --max-bytes 1048576 -o excerpt.bin
python3 "$client" meter
```

An omitted `--length` reads through EOF. Use `--max-bytes` to refuse a larger payload before any file data is fetched. With no `-o`, redirect stdout to a file or pipe. Check the exit status because a downstream process can receive an incomplete stream if a later read fails.

For a project that also contains scripts, textures and a large video, start with a metadata clone. These commands fetch only two selected paths with a combined 64 MiB budget.

```sh
python3 "$client" clone job --ref "$tip"
python3 "$client" pull job --only tools/render.py --only assets/sky.exr \
    --max-bytes 67108864
```

`clone` saves the origin, commit ID and tree in a private `.astra.json` in a new directory. It saves no token or file contents. `pull` always uses that pinned tree, even if the branch moves. Run it again with additional paths to expand the selection. Use `checkout DEST --ref ID --only PATH` for a fresh export without clone metadata. Start a new directory to switch snapshots.

- `--only` selects an exact file or a complete directory subtree. Repeated selections count once. Missing paths and selected symlinks fail before transfer.
- Exports use private directories and files, without restoring execute bits or timestamps. They refuse to follow symlinks below the destination or replace existing files. Use a trusted local directory on a filesystem supporting hard links. Each complete file becomes visible individually. A failure can leave earlier files and empty directories.
- Reads pin the commit first and use [HTTP byte ranges](https://www.rfc-editor.org/rfc/rfc9110.html#section-14.1.2) of at most 8 MiB. The client checks the 206 status, exact span, size, commit, strong ETag and SHA-256 for each response. The gateway supplies the digest and is trusted to verify the origin.
- `meter` reports gateway-wide payload counters since startup. Isolate other clients when comparing deltas. The top-level file counter excludes metadata, transport and the extra bytes needed to verify chunks at the storage service. The Mac’s direct R2 helper also reports [separate R2 download counters](GATEWAY.md#direct-r2-download-counters).

## Keep the write tied to the inputs

Suppose a trusted coordinator has already forked a worker branch containing `videos/shot.json`. The worker may read the entire workspace and can write to `videos` on that branch. Run the following in a private directory with the same client and environment as above.

```sh
set -eu
python3 "$client" clone review-job
python3 "$client" pull review-job --only videos/shot.json --max-bytes 1048576
# Edit the selected file here.
python3 "$client" push review-job/videos/shot.json videos/shot.json \
    --base-from review-job -m "Adjust shot settings"
```

`--base-from` takes the saved commit from the clone and checks its gateway address. It is an alternative to `--base ID`. The destination branch still comes from `-b` or `ASTRA_BRANCH`. Protect the local metadata as part of the job. The command leaves the original clone pinned. A stale head fails instead of overwriting a concurrent change. A different tunnel port has a different origin, so supply an independently verified `--base` after reconnecting through a new tunnel. If neither option is supplied to an ordinary `push`, it observes the current branch head just before publication. That mode cannot detect changes made while the agent worked on an older version.

## Rename a remote file and publish new bytes

Suppose the worker will replace `videos/rough.mp4` with a new render named `videos/final.mp4`. Pin the branch before rendering and upload the finished local file.

```sh
python3 "$client" clone edit-job
# Finish and close final.mp4 locally.
python3 "$client" push final.mp4 videos/final.mp4 \
    --move-from videos/rough.mp4 --base-from edit-job -m "Publish the final cut"
```

`--move-from` requires `--base-from DIR` or `--base ID`. Both remote paths must be writable. The old path must be a regular file and the new path must be absent under an existing directory. A single conditional commit moves the name, preserves the remote mode and replaces the content. Earlier snapshots keep the old file. The command leaves the local source and clone untouched.

The client sends the full replacement file and checks both paths on each upload reply. Older gateways reject the request. If a reply is missing a path or reports a different path, inspect the branch and retry the same request against its original base. Never split the operation into a push and a delete.

## Recover an interrupted push

The client hashes a finished regular file in bounded blocks, then streams the missing bytes. Keep the source unchanged through publication. The gateway verifies each block and the completed file. A successful push prints a commit ID to stdout. The base, upload ID and initial byte offset go to stderr.

1. After a disconnect or process restart, repeat the command with **the original pin**, same token, branch, path, `--move-from` if used, message and file contents. The gateway returns the acknowledged offset or the receipt for a completed publication. The client rehashes the source locally and skips acknowledged bytes.
2. If the base is stale, inspect `head` and `log`. Exit code 3 means a conflict or failed precondition. Review the new revision before choosing another base. A fresh push without `--base` uses the head observed at the start of that invocation.
3. Use `cancel UPLOAD_ID` to discard an abandoned, unpublished transfer with its original credential. Check the branch first when publication might already have happened. A cancellation cannot undo a published commit.

The current gateway expires inactive uploads and receipts after 24 hours. Revoking or rotating the credential also prevents resuming under its old identity. After expiry or an ambiguous outcome, check the destination history for the `Astra-Upload` ID. Storage capacity, upload limits and staging space are separate constraints. A first successful 2 GB push sends 2 GB from the worker to the gateway.

## Command reference

Use `python3 scripts/astra.py [-b BRANCH] COMMAND`. The branch defaults to `ASTRA_BRANCH` or `main`. HTTP is allowed only at `127.0.0.1`, `localhost` or `[::1]`. For HTTPS use a trusted certificate and a bare origin without path, query or credentials. The client connects directly, ignores redirects and reads the bearer token only from `ASTRA_TOKEN_FILE`.

| Command | Result |
| --- | --- |
| `access` | JSON write grant and maximum upload size |
| `head [REF]` | Raw commit ID |
| `branches`, `log [REF] [-n N]` | JSON branch names or first-parent history |
| `fork NAME [--base ID]` | Create a branch and print its commit ID |
| `ls [PREFIX] [--ref REF]` | JSON tree filtered locally by path component |
| `clone DIR [--ref REF]` | Pin metadata in a new directory |
| `pull DIR --only PATH` | Add selected files at the clone's pin |
| `checkout DIR --only PATH [--ref REF]` | Sparse export to a new directory |
| `get PATH [--ref REF] [--offset N] [--length N] [-o FILE]` | Exact binary data |
| `link PATH [--ref REF] [--at SECONDS]` | A pinned `astrafs://` link for a file or movie timestamp, checked using metadata only |
| `push SOURCE PATH [--base ID or --base-from DIR] [-m MESSAGE]` | Upload or resume one file and print the new ID |
| `push SOURCE PATH --move-from OLD_PATH (--base ID or --base-from DIR)` | Rename and replace a remote file in one commit |
| `cancel UPLOAD_ID`, `meter` | JSON cancellation status or transfer counters |

Git's [partial clone](https://git-scm.com/docs/git-clone) defers object retrieval. [Sparse checkout](https://git-scm.com/docs/git-sparse-checkout) selects working-tree paths. Astra uses its own HTTP protocol and [DriftFS snapshots](FORMAT.md) for those workflows and for reads inside large files. Tree operations still require the full metadata response. Use the [native Linux client](../README.md#build-and-run) for a mounted workspace, merge, audit or multi-file transaction.

Run `python3 tests/test_astra_cli.py` for local HTTP fault tests and a real gateway round trip. Export `DRIFT_BIN` pointing at a built Linux executable to exercise the Blood backend. Otherwise the integration test uses the reference codec.
