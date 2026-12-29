# Local write durability on Boat

On the [revised Astra prototype at cd561f3](lsvd-layer-cd561f3.json), **the result depends on where the timer stops**. Through file `fsync`, LSVD finished sooner at 31 of 32 matched 4 KiB addresses and all 32 matched 16 KiB addresses. Including the guest disk barrier, Astra v2 finished sooner at 26 and 28 addresses respectively. The final guest barrier accounted for most of LSVD’s elapsed time.

![Astra and LSVD times at both completion points](lsvd-layer-cd561f3-endpoints.svg)

| Cumulative median time | Astra v1 local | Astra v2 local | LSVD objects | Astra v1 published |
| --- | ---: | ---: | ---: | ---: |
| 4 KiB through file `fsync` | 1.520 ms | 1.402 ms | 0.514 ms | 21.492 ms |
| 4 KiB through guest `syncfs` | 2.430 ms | 2.093 ms | 3.068 ms | 24.334 ms |
| 16 KiB through file `fsync` | 1.328 ms | 1.313 ms | 0.442 ms | 20.443 ms |
| 16 KiB through guest `syncfs` | 2.373 ms | 1.791 ms | 3.727 ms | 22.278 ms |

Both v1 and v2 ran from the same unmodified source revision. The chart separates the three timed stages and shows their individual medians. The table above computes the cumulative time per edit before taking the median.

![One edit through file sync and guest sync](lsvd-layer-cd561f3-edits.svg)

The v2 write-ahead log (WAL) requires the original local base file. LSVD also produces a standalone backing image. The v1 branch performs additional versioned publication. These different outcomes limit what a timing comparison can establish. This lab covers a fixed-length file with one writer. None of these paths uploads to R2. A successful local v2 sync alone does not let another machine read the edit.

## Four local completion paths

Every arm exposes one 64 MiB file through a direct-I/O, single-threaded Linux FUSE 3 mount. The application issues one request at a time. A timed edit includes the write call, file `fsync`, then [Linux `syncfs`](https://man7.org/linux/man-pages/man2/syncfs.2.html) on the **backing guest filesystem**. This last step can include unrelated dirty kernel pages on that filesystem. It cannot drain buffers still held by a user process.

| Arm | File sync completes | Input to an independent reader |
| --- | --- | --- |
| Astra v1 journal | Linux write combining drains into the local SQLite FULL transaction | Unchanged objects with a quiescent copy of the database and WAL. The reader rebuilds its shared-memory index. |
| Astra v2 WAL | The Blood process appends a batch and synchronizes the native write log | The original immutable base inode with the log, reopened read-only by a fresh process |
| LSVD objects | The pinned C++ library drains pending translation work to its file backend | A copy of the backing objects with an empty cache |
| Astra v1 branch | The adapter forces a branch update through a loopback HTTP gateway after local sync | Only the published objects with a new gateway, client and journal |

The [LSVD adapter](../../scripts/lsvd_lab/volume.py) uses `LSVD_BACKEND=file`, `LSVD_CACHE_SIZE=32M` and `LSVD_WLOG_SIZE=128M`. Both v1 mounts include their own loopback gateway. Background synchronization is disabled so publication cannot race a measured operation. A new v2 mount starts with its local base already present. The initial read comparison includes v1’s loopback page fetches.

Each run used an isolated four-vCPU AMD EPYC Boat guest with Linux 7.0.0-44, ext4, FUSE 3.14.0 and Python 3.12.3. The same Blood 0.0.25 compiler built the v1 CLI and v2 helper in release mode. Build and setup time was excluded. The operating system and backing storage stayed live across the crash, single-edit and batch phases.

The comparison uses [CCI-MOC/lsvd-rbd at a73bbe5](https://github.com/CCI-MOC/lsvd-rbd/tree/a73bbe5d52f3375104fb2363775f1a81323e7852) and the same [library build](../../scripts/lsvd_lab/build-lsvd.sh) as the [earlier comparisons](../LSVD-BENCHMARK.md). In this revision [`rbd_flush`](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/liblsvd.cc#L117-L125) calls the [translation flush](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/image.cc#L253-L268). [Recovery from an unclean local cache](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/write_cache.cc#L349-L353) returns before the disabled replay code. The adapter maps synchronous flags and dirty close to the real `rbd_flush`. The lab measures ordinary LSVD write returns separately and grants durability credit only through the explicit completion path. It makes no inference about a different LSVD revision or remote backend.

## Matched edits and reads

The [workload generator](../../scripts/lsvd_lab/layer_workload.py) uses the prior 64 MiB fixture and deterministic offsets. For single edits all four mounts stay open. They take turns at each address with a randomized Williams square. Each block of four addresses gives each engine every position once and each ordered pair of engines one adjacent turn at the same address. Each size has 32 matched edits. The application checks immediate readback outside the timer. A fresh process verifies every byte after each group of 32 edits, before any writer closes.

Subtracting times at matching addresses can give a different sign from subtracting independent medians. The reported paired change is the median of those individual differences. The exploratory 95% percentile intervals resample eight complete four-address blocks 20,000 times per size. A single guest cannot characterize variation across hosts. Neither a count of faster calls nor a small median gap establishes superiority.

![Eight balanced rounds of read and write batches](lsvd-layer-cd561f3-batches.svg)

On that guest, v2 served first reads sooner than LSVD in eight of eight 4 KiB rounds and seven of eight 16 KiB rounds. It also completed all eight 16 KiB overwrite batches sooner. The v1 journal served every repeat-read batch sooner than v2, and won seven of eight 4 KiB overwrite rounds and six of eight 16 KiB rounds. **Worst cases still matter.** For 4 KiB overwrites the slowest v2 batch took 182.953 ms against LSVD’s 15.934 ms. The report lists all maxima alongside the paired medians and counts.

Each of eight rounds uses fresh application caches, the same seed for all four engines and a balanced order. The guest page cache can be warm. Each arm runs 128 random first reads at 4 KiB, repeats them, then does the same at 16 KiB. The first two write batches scatter edits over disjoint pages. The next two revisit 16 of those addresses eight times each, shuffled independently at each size. Each batch ends in both barriers. An independent reader checks the full image after every batch while the writer remains open. The last read batches revisit all scattered addresses after 512 edits.

The traces record elapsed and percentile times separately. Each write records backing-file and cache-file size changes. These are logical file lengths, so sparse allocation, write amplification inside the storage device and cumulative traffic need separate measurements. One 4 KiB v2 edit adds 4,240 bytes and one 16 KiB edit adds 16,528 bytes. Each native batch has a 64-byte header, a 32-byte footer and 48 bytes per record. The revised log also overwrites a 32-byte seal in its header on each sync. LSVD can overwrite its allocated cache without growing it. This exercise remains below the prototype’s 128 MiB log and 65,536-record limits.

Over the 64 single edits on the revised guest, the log grew by 664,576 bytes. The LSVD object files grew by 917,504 bytes. The v1 journal arm added 1,034,408 bytes to its cache and the v1 published arm added 2,750,518 bytes to its backing objects. These numbers measure different data structures. They do not measure bytes transferred to cloud storage.

## Recovery and memory

![Recovery after killing the writer and mount memory peaks](lsvd-layer-cd561f3-recovery.svg)

All 20 cases that required recovery of the edit returned the new image. The six cases with a bare write or only a backing `syncfs` returned the prior image. All 136 independent checks during the timing phases matched, including 128 checks after individual batches. A plain write return cannot serve as a promise that the edit will survive the writer’s death.

Each crash trial uses a separately seeded image. After observing a new 4 KiB edit through the open handle, the harness applies the specified barrier and sends `SIGKILL` to the entire writer process group. The close case closes the file first. The reader hashes the full image from scratch. LSVD additionally reopens with the original cache. The published v1 arm covers the two explicit publication modes. The ordinary Astra handle semantics are tested in the v1 journal arm.

A process kill leaves the kernel and disk running. This test cannot establish physical power-loss safety, machine-loss tolerance or protection against replacing a complete log with an older copy. The memory figures use the kernel’s approximate [`VmHWM` peak](https://man7.org/linux/man-pages/man5/proc_pid_status.5.html) for each persistent process, sampled outside the timers before unmount. Mount and helper peaks can occur at different times. They exclude transient CLI subprocesses and the workload driver.

## Log integrity

![Both old processes accepted stale data after exact-boundary truncation. Both revised processes refused it.](lsvd-layer-cd561f3-faults.svg)

The [fault probe](../../scripts/lsvd_lab/layer_veto.py) rebuilt the [first prototype at 26d60c3](lsvd-layer-26d60c3.json) on the revised guest. The executable matched the original by SHA-256. It reported success twice, then silently lost the second edit when we shortened the log exactly to the first complete batch. Both a reader and a writer returned the prior contents. The revised format keeps a copy of the latest batch seal in the log header. Both processes detected the shortened log and refused to open it. This prevents a silent stale read in that case. It does not recover the missing data.

**The revised prototype can still lose edits undetected if the entire log disappears or someone restores the complete directory to an earlier state.** The seal lives in the log itself. Deployment would need an independent durable record of the expected version and a recovery source.

Before timing the revised build, the driver required the paired damage results, three native unit tests, 18 strict fault tests, 34 mount and client tests, a native replay check, and Linux syscall traces. The traces included one clean sync and injected I/O errors during the batch write, seal write and final file sync. The worker returned an error for every failed sync. Tracing stopped before the timing runs.

The original guest’s [two clocks](lsvd-layer-26d60c3-endpoints.svg), [single edits](lsvd-layer-26d60c3-edits.svg), [batches](lsvd-layer-26d60c3-batches.svg) and [crash outcomes](lsvd-layer-26d60c3-recovery.svg) remain available as a record of that unsafe prototype. Both intervals against LSVD through guest `syncfs` crossed zero. The two guests varied widely even on the identical LSVD binary. Comparing elapsed times across those guests cannot isolate the effect of the new log.

An earlier setup attempt on the original guest hit an LSVD abort with nested temporary cache paths. The harness moved verifier roots directly under `/tmp` before restarting the entire crash suite. During the revised setup, a missing Python dependency in the new fault probe stopped a separate guest before timing. The probe now uses only the standard library and the pinned client. The harness prepares all archives before starting a guest. Neither trace drops any timed trials.

## Reproduce

From the repository root, verify recorded traces with Python 3.10 or newer. The commands below run offline.

```sh
python3 -IB tests/test_lsvd_layer.py
lab=scripts/lsvd_lab
out=$(mktemp -d)
for revision in 26d60c3 cd561f3
do
  trace="docs/benchmarks/lsvd-layer-$revision.json"
  python3 "$lab/layer_report.py" "$trace"
  python3 "$lab/layer_plot.py" "$trace" "$out"
done
for figure in "$out"/*.svg
do
  cmp "$figure" "docs/benchmarks/${figure##*/}"
done
```

The next command **starts one billable disposable guest** using the [Boat lab setup](../TEST-LAB.md). It builds from immutable Git archives, verifies transfers and executable hashes, runs kernel and protocol checks, records the three sequential probes and stops the guest. The guest has a one-hour TTL and no inherited environment or snapshots. Results go under the printed lab directory. Use only trusted Git revisions.

```sh
python3 scripts/lsvd_lab/layer_boat.py --new --revision cd561f3a0a8b2d42cb3fbf3a498b34bbbbdd16c2
```

To reproduce only the original unsafe run, substitute `26d60c37a1ec412f96f1079c8121ec19f1f198f8` as the revision. This disables the revised log checks for that run.
