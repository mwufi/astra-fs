# Git status on a pinned Linux mount with a fresh gateway

**Mount startup plus the first clean Git status took a median 705.90 ms on demand and 291.11 ms with preload.** Preload reduced that total in all eight paired trials on one Linux VM. The median within-pair saving was 423.50 ms, with a range of 334.65–505.94 ms. Preload took longer to mount in six pairs and had higher median times on both repeats.

## Timings

The [eight timing trials](linux-git-fresh-10774af.jsonl) contain 48 status rows. Each mode has eight observations per step. Times are in milliseconds. P95 uses nearest rank, so it is the **largest observation** in each group. Eight pairs give little information about tail latency.

| Step | Snapshot median | Snapshot p95 | Preload median | Preload p95 |
| --- | ---: | ---: | ---: | ---: |
| Mount to ready | 199.12 | 333.50 | 222.34 | 230.47 |
| First status alone | 495.68 | 596.74 | 72.76 | 93.35 |
| **Mount + first status** | **705.90** | **806.13** | **291.11** | **318.71** |
| First repeat | 11.06 | 431.20 | 25.43 | 65.28 |
| Second repeat | 10.03 | 12.55 | 12.19 | 70.99 |

The [driver](../../tests/bench_linux_git.py#L184) adds the two timed intervals before rounding each `first_total_ms`. The table summarizes each series independently, rounding decimal ties up. The paired saving uses the difference between the two totals in each trial. Snapshot ran first in odd trials and preload first in even trials.

The repeats reused the same mount and local Git index. In trial 3, snapshot's first repeat took 431.20 ms and fetched 37,983 bytes in 943 ranges. The other 31 repeats fetched zero file bytes. Preload's first repeat had a median of 58.83 ms when preload ran first and 11.67 ms when it ran second. These runs do not establish the cause of either variation or a repeat-status speedup.

## What crossed the gateway

Each pair used the same immutable commit of the [synthetic worktree](../../scripts/labs_monorepo.py#L107). Its 32 packages and two top-level files total 1,026 regular files, 5–84 bytes each, or 41,255 logical bytes. The following file counters held in every pair, including the [separate one-pair profile](linux-git-fresh-10774af-profile.jsonl). Only the profile recorded all mount-client HTTP calls.

| Interval | Snapshot file responses | Preload file responses | Snapshot HTTP calls | Preload HTTP calls |
| --- | --- | --- | ---: | ---: |
| Mount | None | 1 batch of 1,026 files, 41,255 bytes | 2 | 3 |
| Index setup | None | None | 0 | 0 |
| First status | 1,027 ranges, 41,260 bytes | None | 1,027 | 0 |
| **Mount + first status** | **41,260 bytes** | **41,255 bytes** | **1,029** | **3** |

Both mounts called `GET /v1/access` and `GET /v1/tree`. Preload added one `POST /v1/small` before readiness. Snapshot returned five bytes more than the logical tree, with one extra range. The logs omit paths, so they cannot identify that read.

The profile recorded 1,029 FUSE read callbacks and 1,317 getattr callbacks for the first status in each mode. Its file HTTP calls took 424.15 ms during snapshot status and 3.85 ms during preload startup. These are single traced samples excluded from the timing table. `http_ms` covers only file requests. `http_requests` includes metadata and excludes the controller's meter polls.

`file_bytes` counts verified file response bodies. It excludes HTTP headers, access and tree bodies, and request JSON. Re-encoding the sorted fixture paths under `work/` with a 64-character pin yields a 36,095-byte preload request body.

The [mount client](../../scripts/astra_mount.py#L104) checks `X-Astra-Commit`, `X-Astra-SHA256`, the response length and every single-chunk content ID. The [ordinary reader](../../scripts/astra.py#L292) checks the range, commit, strong ETag and body hash. The JSONL records counters, without raw headers or total wire bytes. One batch can span up to [64 storage ranges](../GATEWAY.md#optional-small-file-batches). Storage GETs, storage bytes and remote latency were unmeasured.

## Setup and reproduction

At `10774af6da0b6829010716986797350c846bb1fc`, each mode used a [fresh native gateway process](../../tests/bench_linux_git.py#L146) on loopback with `--batch-small`, the same local store within each pair, and a new read-only FUSE mount. Only preload passed `--preload-small`. Gateway readers, frame caches and counters started fresh. Host caches stayed intact.

The Git directory stayed local. Each mode rebuilt its index with `git read-tree HEAD` and ran `git status --porcelain=v1 --untracked-files=all` three times. The harness required clean output and checked every mounted file's SHA-256 after the timed passes.

The combined time covers mount launch through readiness, including any preload, and the first status command. The timer excludes fixture creation and publication, gateway launch, index setup, meter calls, profiling markers, checksum verification and teardown. This comparison covers a full scan that fits in one batch. It does not measure sparse access, writable mounts, larger repositories or cloud storage.

Use the [Linux mount prerequisites](../LIVE-MOUNT.md#start-the-volume) as an unprivileged user. From the repository root, run the [controller tests](../../tests/test_bench_linux_git.py) and then collect timing and profile output separately.

```sh
out=$(mktemp -d)
blood build --release -o "$out/drift"
export DRIFT_BIN="$out/drift"
python3 -IB tests/test_bench_linux_git.py
python3 -IB tests/bench_linux_git.py --fresh-gateway --modes snapshot preload --trials 8 > "$out/git.jsonl"
python3 -IB tests/bench_linux_git.py --fresh-gateway --modes snapshot preload --trials 1 --profile > "$out/profile.jsonl"
```
