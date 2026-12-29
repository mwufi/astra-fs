# What happens before a filesystem write returns?

Astra spent about 69% of its measured write + fsync time inside the call that syncs the log. The checksum accounted for less than 0.3%. Stock LSVD completed buffered object writes much faster. Giving an LSVD adapter explicit backing-file and directory barriers closed most of the gap. **Astra trailed the adapter at 4 KiB and had no clear lead at 16 KiB.**

These are local Linux experiments on two separate disposable Boat guests with the same release binaries. Each comparison is within one guest. The experiments cover a fixed-size image, one mounted handle per arm and one foreground operation at a time. They do not exercise R2, a remote block backend, host power failure, a complete filesystem namespace or Mac Finder.

## Which endpoint did each arm reach?

![Three mounted endpoints with separate write, sync and total times](matched-file.svg)

Guest 2 performed 72 matched triplets per width, 432 timed operations in total. Each operation starts immediately before the application's `pwrite` and ends after `fsync` on that same handle. No filesystem-wide sync runs in the adapter or timed workload. Each column below uses its own distribution. A positive paired difference means Astra took longer.

| Edit | Median Astra | Median LSVD stock | Median LSVD + sync | Median paired Astra minus LSVD + sync | Astra lower |
| --- | ---: | ---: | ---: | ---: | ---: |
| 4 KiB | 3.581 ms | 0.608 ms | 3.141 ms | +0.245 ms [ +0.015, +0.621 ] | 24/72 |
| 16 KiB | 2.403 ms | 0.484 ms | 2.520 ms | −0.067 ms [ −0.188, +0.292 ] | 40/72 |

Stock LSVD returned sooner than Astra in all 144 pairs. At the extra-barrier endpoint the 95th percentile was worse for Astra at both sizes. The largest 4 KiB observation was on the adapter. There is no basis here for a general speed claim.

* **Astra local** uses the [unaltered ALOG/02 release writer](https://github.com/mwufi/astra-fs/blob/88d1e43d22865f479c72dfafa3c0c9fa40173926/labs/layer/layer.blood#L153-L190). Write stages the extent. Sync seals the batch, checks identities, appends a record, overwrites the expected tip, calls stable file sync, validates and replies. An ordinary write alone carries no durability guarantee.
* **LSVD stock** uses [CCI-MOC/lsvd-rbd a73bbe5](https://github.com/CCI-MOC/lsvd-rbd/tree/a73bbe5d52f3375104fb2363775f1a81323e7852/src) and its local file backend through the existing lab FUSE adapter. The [synchronous write](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/liblsvd.cc#L191-L200) waits for its [cache request](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/image.cc#L169-L230). This path [buffers data for translation](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/write_cache.cc#L518-L542) and writes to a [regular read/write cache descriptor](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/image.cc#L50-L74) using [io_uring writev](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/nvme.cc#L157-L189). The [flush API](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/liblsvd.cc#L117-L125) [invokes translation flush](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/image.cc#L253-L268), which [queues the partial batch](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/translate.cc#L1050-L1066) and [waits for outstanding writes](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/translate.cc#L1015-L1020). Its [local backend](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/file_backend.cc#L241-L249) creates, writes and closes each object with buffered I/O. This is real publication visible to another process. There is no explicit stable-storage call on that path.
* **LSVD + sync** is an additional lab-only adapter, `stable.py`, over the exact same LSVD library. It waits for stock flush, drains [inotify](https://man7.org/linux/man-pages/man7/inotify.7.html) events on only this image's flat object directory, opens and checks each distinct changed regular file, calls [fsync on each file and then the directory](https://man7.org/linux/man-pages/man2/fsync.2.html), and only then replies. Discovery, reopen and validation are inside the clock. The cache remains disposable. Median discovery cost was 58/33 µs, open + file sync + close took 2,422/1,999 µs and the following directory sync took 1.85/1.38 µs. These times are from the second guest, where file sync may also commit directory metadata.

The extra adapter makes the requested barriers more comparable. It cannot equalize failure contracts. LSVD closes the original descriptor before the adapter reopens it. An earlier writeback error can escape a later descriptor, and the pinned C wrapper returns zero after waiting. File and directory errors injected into the added adapter both prevented success. It rejects missing events, overflow, invalid names and unexpected deletions. There is no competing writer in this test. A production design would sync the original descriptor before close, preserve error status through completion, and handle concurrent changes, checkpoints, GC and restart. There is no MSYNC, SPDK, Ceph or network measurement here.

**Preexisting state matters.** The base directory, 64 MiB immutable `base/1`, 40-byte WAL and 40-byte initialization marker exist before timing. [Startup](https://github.com/mwufi/astra-fs/blob/88d1e43d22865f479c72dfafa3c0c9fa40173926/labs/layer/main.blood#L101-L167) creates and syncs metadata before serving. Guest 2 explicitly synced each fixture's files and directories before timing. The root, base directory and three file identities stayed unchanged after every Astra edit. Each edit grew the WAL by the payload plus 144 bytes, reaching 1,495,336 bytes. The LSVD baseline, object directory and caches also exist at start. Both LSVD arms created one new backing object per edit. Independent before/after snapshots outside timers matched all 144 adapter event sets exactly. In guest 1 the observed LSVD object growth was payload plus 4,096 bytes. Logical growth excludes existing cache space and guest device write amplification.

## What occupied the clock?

![Disjoint elapsed intervals inside Astra and LSVD write and sync calls](flush-paths.svg)

Guest 1 interleaved pristine and instrumented variants of both engines. It recorded 32 edits per width per variant using eight randomized four-order Williams squares. `evidence.json` contains all 256 records. The uninstrumented medians below measure two successive boundaries on each call.

| Edit | Astra through file fsync | Stock LSVD through file fsync | Astra through guest syncfs | Stock LSVD through guest syncfs |
| --- | ---: | ---: | ---: | ---: |
| 4 KiB | 2.790 ms | 0.986 ms | 3.580 ms | 5.163 ms |
| 16 KiB | 3.989 ms | 1.431 ms | 5.202 ms | 7.880 ms |

Guest `syncfs` also drains unrelated dirty pages on the same backing filesystem. The second study avoids this confounder. Each timed arm ran one `pwrite`, one file `fsync` and, in guest 1 only, one immediate backing `syncfs`. Immediate byte checks and independent readers were outside those clocks. The first trace also ran readers between the file and guest endpoints, so its final guest counters include verifier copies. Never infer a per-object cost from those counters.

**Instrumentation.** A generated diagnostic writer holds eleven native timestamps per edit in memory and prints them after STOP. Python callbacks bracket FUSE and the two helper RPCs or the real library calls. The host probe checks ordered native timestamps inside their matching RPC, inside the callback, inside the application interval. Subtracting nested calls leaves disjoint spans whose sum must exactly equal the write plus file barrier on every edit. FUSE residuals include Python dispatch, scheduling and application overhead. RPC residuals include copies, framing and wakeups. Stable sync covers all elapsed time in the syscall wrapper including journal and scheduler waits. It cannot isolate media service time. The uninstrumented reader verified both 64 MiB images and the two WALs were byte-identical on a shared-base smoke test.

Raw elapsed intervals are integer nanoseconds. Python uses `perf_counter_ns` for the original mounted clock and `monotonic_ns` for the probes and matched study. Guest 2 reported `clock_gettime(CLOCK_MONOTONIC)`, nominal resolution 1 ns. In guest 1 every Blood `std.sys.Clock.now()` timestamp passed direct cross-process containment against Python nanoseconds, with no epoch conversion. The offline negative tests reject thousandfold rescaling in either direction. Reports divide by 1,000 for microseconds and 1,000,000 for milliseconds. Median component times and median per-edit shares are computed separately. Adding independently rounded medians does not recover the total.

Instrumentation affects the program. Median paired instrumented minus pristine deltas in ms were +0.156 [−0.181, +0.621] and +0.351 [−0.109, +1.121] for Astra, +0.038 [−0.089, +0.169] and −0.170 [−0.336, +0.151] for LSVD. Treat the breakdown as guidance for experiments. All headline endpoint clocks use uninstrumented release binaries.

## How was publication checked?

Both studies use the [same seeded workload](https://github.com/mwufi/astra-fs/blob/88d1e43d22865f479c72dfafa3c0c9fa40173926/scripts/lsvd_lab/workload.py) on a 64 MiB synthetic image. Within each cohort the same edits land at aligned random offsets in distinct 128 KiB pages. Both mounts run a single-threaded FUSE 3 adapter with direct I/O at the mount. Host backing files may use page cache. LSVD uses the existing lab's 32M cache and 128M write log settings. The matched guest reported Linux 7.0.0-44-generic, 4 AMD EPYC vCPUs, ext4, Python 3.12.3 and FUSE 3.14.0. The two studies matched release SHA-256 digests.

Each timed edit was read back immediately. After each width a new process verified a full-image SHA-256 before writer shutdown for every arm. The Astra reader reopens the original base and WAL in read-only mode. LSVD uses a quiescent copy of just the backing objects with fresh caches. The 14 mounted and 14 direct-trace full-image comparisons passed. These are process-cold checks with potentially warm guest page cache. Neither a cold boot nor a power cut was tested.

A separate, untimed `strace -f -yy` process followed the underlying API and its worker threads without measuring FUSE. Traces were stored temporarily in guest RAM. The collector keeps path-free sequences, checksums and counters only. Each traced writer paused before close for its independent reader. Guest 2 showed the following from immediately before write through completion of the file operation.

| Path | Backing sequence, excluding opens/closes | Disk writes 4/16 KiB | Sectors 4/16 KiB | Disk flushes 4/16 KiB |
| --- | --- | ---: | ---: | ---: |
| Astra local | 2 pwrite64, 1 file fsync | 4 / 4 | 56 / 80 | 2 / 2 |
| LSVD stock | 1 pwritev | 0 / 0 | 0 / 0 | 0 / 0 |
| LSVD + sync | 1 pwritev, 1 file fsync, 1 directory fsync | 3 / 3 | 80 / 104 | 2 / 2 |

The [Linux block statistics](https://docs.kernel.org/block/stat.html) use whole-device fields 5, 7 and 16, counted from one. These are completed writes, sectors written in 512-byte units and completed flush requests. Other guest I/O can contribute and requests can merge. For instance, guest 1 saw extra activity during the 16 KiB Astra write before the file barrier. Counts describe the guest virtual disk, without access to the host's physical media. The first trace also showed no synchronous object open flags on stock LSVD. `io_uring_enter` counts include polling, so they cannot determine submitted operation types. The pinned library code establishes the cache write request type.

## How stable is the comparison?

Guest 2 used 12 blocks per width, each containing every permutation of the three arms once in a shuffled order. Raw rows in `comparison.json` retain slot, offset, sizes, elapsed times, relative start and the adapter's four nested intervals. There were no concurrent timed requests and no dropped outliers. The p95 is the nearest-rank statistic. Brackets are descriptive 95% percentile intervals over 20,000 deterministic bootstrap resamples of complete balanced blocks. Pairing uses the exact same edit. There is one guest per experiment, with 4 KiB always preceding 16 KiB. These intervals describe within-run variability and cannot estimate between-machine variation.

* At 4 KiB the median paired difference was +0.550 ms in the first half and +0.217 ms in the second. It was +0.136 ms when Astra ran earlier than the adapter and +0.636 ms when it ran later.
* At 16 KiB the paired result changed sign between halves, from −0.087 ms to +0.326 ms. Astra had the lower median pair in six of twelve blocks. Changes in guest load could explain the small apparent lead.

## Next experiments that preserve completion

1. Test an in-process native mount bridge against both existing endpoints. The helper boundary alone occupied roughly 9–10% of the diagnostic clock. Preserve staged-write visibility, handle ordering, base/marker identity checks, failed-sync poisoning and synchronous open semantics. A combined write + sync RPC applies only when the caller already requested synchronous writes.
2. At queue depths above one, batch overlapping barriers by log sequence. Take a fixed cutoff, sync once and acknowledge only waiters covered by a successful stable barrier. Fail the entire affected group on uncertainty. Keep the zero-wait single-writer path. This cannot speed a lone writer waiting on every call.
3. Separately measure ext4 journal contention with larger samples, reversed width order and multiple fresh guests. Retain the preexisting log and seal. Require equivalent missing-tip, torn-tail, changed-base, injected-EIO and abrupt-stop tests for any new format. Reducing the checksum work alone would reclaim under 0.3% of this single-file profile.

## Replay offline

Use Python 3.11+ and a trusted checkout of Astra at the recorded pin. From this folder, set `repo` to that checkout. The commands below use no network, mounts or guest allocation.

```sh
shasum -a 256 -c SHA256SUMS
python3 -IB assessment.py --source "$repo"
ASTRA_STUDY_SOURCE="$repo" python3 -IB test_checks.py -v
mkdir -p plots
python3 -IB figure.py --source "$repo" --output plots
cmp plots/flush-paths.svg flush-paths.svg
cmp plots/matched-file.svg matched-file.svg
```

Offline checks recompute the workload, ordering, expected images and durations. They validate script hashes, native corruption controls, reported preflight counts and identical release binary fingerprints. Raw system calls and absolute worker timestamps are reduced on the guest. Their reductions can be independently repeated with the following fresh runs.

## Fresh collection

Each command below starts one billable guest. Run separately with authorization and a working Boat CLI. The Git repo must include the benchmark pin and its earlier format control. Run the scripts only with trusted sources. The controller creates fresh output folders, uploads Git archives, checks the Blood 0.0.25 tool digest, builds both releases and runs native and mounted gates. It requests a one-hour TTL, no environment propagation or snapshots, uses a unique label and stops owned guests on exit. The completed study was also checked independently for zero remaining guests by both labels.

```sh
python3 -IB run.py --repo "$repo" --output "$out/instrumented" --new
python3 -IB run_matched.py --repo "$repo" --output "$out/matched" --new
python3 -IB assessment.py --source "$repo" \
  --evidence "$out/instrumented/evidence.json" --comparison "$out/matched/comparison.json"
python3 -IB figure.py --source "$repo" --output "$out" \
  --evidence "$out/instrumented/evidence.json" --comparison "$out/matched/comparison.json"
```

The launcher adapts the original gate log parser for this release's additional startup sync. Successful preflights included 13 mount, 13 client, 8 layer mount, 18 strict fault and 3 native unit cases, plus native protocol and syscall fault probes. Both guests also checked the known failure of the earlier format when an entire synced suffix disappears and rejection by the current reader and writer. A valid rollback of the entire storage directory remains outside that control.
