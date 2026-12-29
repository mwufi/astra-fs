# Astra and LSVD on Boat

Start with [the syscall trace, all 432 samples and replay scripts](../scripts/lsvd_lab/flush/README.md) and the [architecture diagrams](ARCHITECTURE.md). Stock LSVD was faster in all 144 pairs on the local file backend. Its traced flush returned after writing and closing the backing files, with no backing-file `fsync`. Astra's local Blood log issued a barrier. Including a guest-wide `syncfs` also flushes unrelated work.

![Stock LSVD, LSVD with added barriers and Astra's local log](../scripts/lsvd_lab/flush/matched-file.svg)

The closer comparison adds file and directory syncs to the LSVD adapter. Astra trailed at 4 KiB, 3.581 ms versus 3.141 ms. At 16 KiB the paired interval includes zero. Astra's p95 was worse at both sizes. The extra syncs change the adapter and cannot make the failure models identical. These experiments compare single edits to fixed-size local images. They do not measure durable cloud publication, namespace throughput or survival of physical power loss.

The earlier [four-path experiment](benchmarks/lsvd-layer.md) helps locate publication costs in the v1 drive. Its file-flush and guest-wide rankings measure different endpoints.

## Smaller overwrites on Boat

The [six balanced rounds](benchmarks/lsvd-boat-54f042e.json) compare `25aa1a1` with `54f042e` and one LSVD build. The newer Astra build stores small material overwrites separately from the unchanged sides of a verified frame. It also includes CPU and journal changes. This comparison measures the combined builds. [The native patch experiment](PATCHES.md) isolates the write layout.

![Paired batch and synchronous timings in both orders](benchmarks/lsvd-paired-54f042e.svg)

For a 128-call spread batch the 4 KiB publication median fell from 180.91 to 108.85 ms. LSVD measured 24.83 ms. At 16 KiB it fell from 241.35 to 172.08 ms with LSVD at 51.15 ms. Astra improved in 13 of 18 matched batches and LSVD finished first in all 18. All 54 fresh-image checks passed. The tested process kills preserved writes after local sync or close and lost the open unsynced write on both stacks. These tests leave the backing machine running.

Single edits cost less storage. Median growth fell from 152,900 to 27,447 bytes at 4 KiB and from 153,800 to 43,565 at 16 KiB. Latency remains inconclusive for this change. In the [first order](benchmarks/lsvd-sync-54f042e.json) a 4 KiB write improved and a 16 KiB write slowed. In the [opposite order](benchmarks/lsvd-sync-54f042e-reverse.json) both slowed. The unchanged LSVD 4 KiB median moved from 2.465 to 20.041 ms. Time-varying guest costs make a single order unreliable. The primary remaining cost in the isolated [gateway profile](benchmarks/lsvd-profile-54f042e-candidate.json) is publication. Subsequent tests compare operations interleaved on the same guest.

## How long until a single write is published?

On a single Boat VM, Astra [25aa1a1](https://github.com/mwufi/astra-fs/commit/25aa1a1978d78da1a910c7365d769903bf23f129) completed a 4 KiB write through publication and the guest disk barrier in **52.49 ms** at the median. The [previous commit](https://github.com/mwufi/astra-fs/commit/8e5865d9788b46e14788bb090ca9926fd962f0f3) took **209.73 ms**. That is a 75% reduction. LSVD took **2.78 ms**. For 16 KiB, the corresponding times were **43.78 ms**, **200.56 ms** and **5.29 ms**. The new version beat the previous one on all 64 matched writes. LSVD remained faster on all 64.

![End-to-end per-write latency and separate route diagnostics](benchmarks/lsvd-sync-tcp.svg)

The two Astra builds had identical Blood binaries. Their [only behavioral difference](https://github.com/mwufi/astra-fs/compare/8e5865d9788b46e14788bb090ca9926fd962f0f3...25aa1a1978d78da1a910c7365d769903bf23f129) enabled `TCP_NODELAY` on the gateway's HTTP connections. The server writes headers and body separately. A small reply could wait for a delayed acknowledgment of the headers. A separate 4 KiB replay measured three waits of about 40 ms each disappearing from the head lookup, patch and tree reload. Local disk times also varied, so the total change includes guest noise.

The [reverse-order check](benchmarks/lsvd-sync-tcp-reverse.json) ran the new Astra build first after the six batch rounds, with the same LSVD binary and the same workload. The 4 KiB medians were 172.80 ms before the TCP change, 54.83 ms after it and 3.25 ms for LSVD. At 16 KiB they were 165.93, 53.29 and 1.85 ms. The changes in Astra's medians were 68.3% and 67.9%. Every paired operation had the same ranking in both passes. They share one guest and one trace, so the two runs show sensitivity to order and VM activity.

### Completion costs

Each timing below is an independent median or p95 in milliseconds over 32 operations from the [full per-write trace](benchmarks/lsvd-sync-tcp.json). Flush includes the local sync, publisher, confirmation checks and FUSE overhead on Astra. LSVD uses `rbd_flush`. The total for each operation is its write call, flush and guest `syncfs` combined. Independent medians generally do not sum.

| Engine | Size | Write call | Local sync | Publisher | Flush | Guest syncfs | Total | Total p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8e5865d | 4 KiB | 0.339 | 10.584 | 189.927 | 203.923 | 7.137 | 209.732 | 292.317 |
| 25aa1a1 | 4 KiB | 0.286 | 5.269 | 42.493 | 47.456 | 3.284 | 52.491 | 87.455 |
| LSVD | 4 KiB | 0.110 | – | – | 0.193 | 1.924 | 2.776 | 14.956 |
| 8e5865d | 16 KiB | 0.502 | 8.852 | 181.104 | 190.610 | 5.416 | 200.558 | 286.754 |
| 25aa1a1 | 16 KiB | 0.282 | 4.317 | 34.474 | 40.386 | 2.505 | 43.784 | 68.917 |
| LSVD | 16 KiB | 0.165 | – | – | 0.338 | 4.593 | 5.290 | 19.657 |

The [per-write probe](../scripts/lsvd_lab/barriers.py) uses the first 32 disjoint offsets from each spread workload of seed 4531. Each `pwrite` is followed by a full lab publication and guest `syncfs` before issuing the next one. Outside the timer, it checks the just-written bytes through the open handle. After all 64 writes it copies the backing objects while the writer is still open. A new process with empty client state reads the entire image and compares it to the expected SHA-256. This final check covers all changed ranges. The probe does not restart the client after every write.

A second, instrumented run on a fresh image bypasses FUSE to isolate the publication steps. Its timings are inclusive. In the 25aa1a1 replay of 4 KiB writes, the median patch request took 17.41 ms. That included 15.12 ms inside the gateway patch operation, including 14.42 ms in the native patch call. The separate tree request took 5.92 ms, the head request 1.68 ms, recording the pending operation 2.65 ms and local acknowledgment 2.31 ms. The probe checks the resulting full image again. These intervals come from different executions than the timed rows above.

Both Astra revisions fetched zero bytes of old file content through the client during these edits. Their gateways still read and rewrote 128 KiB of object payload for a typical 4 KiB edit. Median object growth, including metadata, was about 152,900 bytes for Astra and 8,192 for LSVD. A 16 KiB edit added 153,800 and 20,480 bytes respectively. These are measured changes in local object-store file lengths. A real R2 round trip, transfer cost, long-term garbage collection and loss of the underlying machine remain untested here.

### The same two builds with 128 calls per batch

In the [six-round comparison](benchmarks/lsvd-boat-tcp.json), 25aa1a1 published a batch faster than 8e5865d in 17 of 18 matched trials. LSVD finished all 18 sooner. Each of the 54 snapshots passed a full-image read with a fresh client. Both Astra revisions recovered every tested local sync and close after a process kill, and both lost the open unsynced write.

![Six counterbalanced rounds for 8e5865d, 25aa1a1 and LSVD](benchmarks/lsvd-boat-tcp.svg)

| Batch through publication | Before ms | After ms | LSVD ms | Faster than before | Faster than LSVD |
| --- | ---: | ---: | ---: | ---: | ---: |
| Spread 4 KiB | 235.61 | 161.10 | 23.51 | 6/6 | 0/6 |
| Spread 16 KiB | 309.51 | 193.33 | 46.34 | 6/6 | 0/6 |
| One 4 KiB block | 140.25 | 79.97 | 21.45 | 5/6 | 0/6 |

Median publication time fell 31.6%, 37.5% and 43.0% respectively. Each batch paid for one publication. The same-block batch on 25aa1a1 varied from 48.12 to 220.16 ms. Its median time in the 128 write calls alone rose from 11.13 to 25.92 ms, splitting the matched wins three each. The socket change affects the gateway responses. The buffered write calls and repeated reads do not send HTTP requests in this trace, so their variation indicates scheduling and measurement noise.

LSVD still leads on first reads by a wide margin. The initial 128 scattered 4 KiB reads took 416.91 ms on 25aa1a1 and 13.03 ms on LSVD. Even the cached repeat had medians of 11.29 and 5.60 ms respectively. Small timings and rankings varied across guests and revisions. Compare the paired runs for each change independently.

In the [8e5865d replay](benchmarks/lsvd-profile-tcp-baseline.json) and [25aa1a1 replay](benchmarks/lsvd-profile-tcp-candidate.json) the three publisher requests for the 4 KiB spread batch took 188 and 73 ms respectively. The 128 HTTP calls during the first pass of 4 KiB reads still took 248 and 268 ms. That leaves initial demand reads as a distinct bottleneck.

### Earlier control

On this same VM we first compared [52441c9 and dac16fa](benchmarks/lsvd-sync-dac16fa.json). The gateway's median pack reads and writes for a single 4 KiB edit fell from 2,208,719 bytes in each direction to 131,072 bytes. Median full time fell from 192.34 to 178.52 ms while p95 rose from 217.55 to 253.41 ms. At 16 KiB the full time fell from 187.94 to 170.96 ms. The [route timings](benchmarks/lsvd-sync-dac16fa.svg) explain why much smaller object writes alone did little for latency. The TCP experiment above uses a new control at 8e5865d to isolate the network change from intervening filesystem work.

In the [corresponding six-round batch comparison](benchmarks/lsvd-boat-dac16fa.json), publishing 128 scattered 4 KiB writes fell from 1,255.97 to 260.89 ms, versus 25.18 ms on LSVD. All 54 fresh-image checks passed. Combining 128 writes amortizes the cost of the publication requests, which explains why this result improved far more than the one-write timings.

## Replicated Linux write-combining experiment

[Astra 52441c9](https://github.com/mwufi/astra-fs/commit/52441c9527d3200854b5ed26dea161d0cd575314) is the baseline. [Astra 71baa86](https://github.com/mwufi/astra-fs/commit/71baa86f590e9119f65cfaafea9eee8920f16765) adds bounded frame patches, ordered sparse extents and Linux write combining. We repeated the full six-order comparison on two independent Boat guests. All three executables had identical hashes across guests. See the [first run](benchmarks/lsvd-boat.json) and [independent repeat](benchmarks/lsvd-boat-replicate.json).

![Measured read, write-return and publication times for the two Astra revisions and LSVD](benchmarks/lsvd-boat.svg)

All values in the chart are medians across 12 batches per engine. Each batch contains 128 calls. The last two columns below count rounds in which the candidate was faster on the same guest and seed. Cold refers only to application caches. Both guests reported four AMD EPYC vCPUs, Linux `7.0.0-44-generic`, FUSE 3.14.0 and Python 3.12.3.

| Workload | Before ms | After ms | LSVD ms | Faster than before | Faster than LSVD |
| --- | ---: | ---: | ---: | ---: | ---: |
| First read, 4 KiB | 266.80 | 310.55 | 13.24 | 4/12 | 0/12 |
| Repeat read, 4 KiB | 5.53 | 5.13 | 7.79 | 6/12 | 10/12 |
| First read, 16 KiB | 266.70 | 264.81 | 14.87 | 7/12 | 0/12 |
| Repeat read, 16 KiB | 6.04 | 4.99 | 8.30 | 9/12 | 10/12 |
| Spread 4 KiB, write calls | 790.08 | 4.86 | 15.54 | 12/12 | 12/12 |
| Spread 16 KiB, write calls | 799.70 | 21.19 | 15.96 | 12/12 | 2/12 |
| One 4 KiB block, write calls | 398.92 | 7.82 | 13.00 | 12/12 | 7/12 |
| Spread 4 KiB, published | 1,277.35 | 283.29 | 24.53 | 12/12 | 0/12 |
| Spread 16 KiB, published | 1,189.24 | 350.11 | 31.32 | 12/12 | 0/12 |
| One 4 KiB block, published | 547.31 | 141.66 | 22.77 | 12/12 | 0/12 |

Publication of spread 4 KiB updates improved by **77.8%**. The time taken by the write calls alone is a different contract. Killing the candidate mount immediately after a normal write lost that unsynced write on both guests. The baseline recovered it. Both versions recovered every tested `fsync`, `fdatasync`, `O_SYNC`, `O_DSYNC` and successful close. No probe advanced the gateway head. All 108 fresh-image checks passed.

Short timings varied substantially. For example the candidate returned 128 repeated writes to one address in 24.86 ms on the first guest and 4.98 ms on the second. LSVD took 11.84 and 13.44 ms respectively. The medians reverse the ranking. The first 4 KiB read pass also got slower in the pooled results. The same six seeds were used twice, so these are paired measurements on two hosts, without a population-level significance claim.

### What changed in the write path

The [Linux combiner](../bridges/astra_live.py) buffers changed bytes in order. Dirty reads overlay the latest writer on each covered range and request the old pin only for gaps. Draining the batch sorts connected spans and commits them to the shared sparse journal in one transaction. Spread 4 KiB and 16 KiB writes each used to fetch 16 MiB of original file data from the gateway. The candidate fetched zero bytes of old file payload across the write, local sync and publication for every batch tested. The gateway still reconstructs affected storage frames.

| Workload | Candidate p95 write call, µs | Local fsync, ms | Publisher, ms | Object growth before / after / LSVD, bytes |
| --- | ---: | ---: | ---: | ---: |
| Spread 4 KiB | 55.03 | 12.47 | 259.77 | 18,943,156 / 13,553,728 / 528,384 |
| Spread 16 KiB | 151.75 | 12.38 | 304.81 | 19,406,292 / 15,346,013 / 2,101,248 |
| One 4 KiB block | 191.06 | 4.72 | 122.07 | 2,265,360 / 153,644 / 528,384 |

These are independent medians, including the median of per-batch p95 values. In the [first guest's baseline diagnostic](benchmarks/lsvd-profile-baseline.json), spread 4 KiB writes spent 261 ms in 128 HTTP reads and 232 ms in 128 SQLite transaction exits. The [candidate replay](benchmarks/lsvd-profile-candidate.json) avoided both during the write calls. Its flush spent 183 of 204 ms in three gateway requests. Updating the same block repeatedly required only one journal write at the barrier.

## What the comparison measures

A client issues blocking `pread` and `pwrite` calls to one open file at queue depth one. It sees either an Astra branch through the [Linux live adapter](../scripts/astra_mount.py) and loopback Blood gateway, or a fixed-size LSVD image through a thin [binding](../scripts/lsvd_lab/volume.py) to the real C++ library. Both paths use single-threaded FUSE 3 with direct I/O. The first write-combining comparison used two separate Boat VMs. The later controls shared a third VM and ran sequentially. Within each VM, object directories, caches and journals share one ext4 filesystem. No R2 or Ceph service is involved. The Astra path includes HTTP, hashing and revision publication. The LSVD path handles block translation, logging and caching without a file namespace.

The comparator is [CCI-MOC/lsvd-rbd at a73bbe5](https://github.com/CCI-MOC/lsvd-rbd/tree/a73bbe5d52f3375104fb2363775f1a81323e7852). We pinned the parent of [the upstream change that removed its local object backend](https://github.com/CCI-MOC/lsvd-rbd/commit/27b319f3139603c53f5b605a892c2d44be7e3bb0). The [build script](../scripts/lsvd_lab/build-lsvd.sh) compiles the upstream library sources with GCC, optimization level 2 and the standard `<set>` header preincluded. It leaves the original algorithms intact. LSVD has a 32 MiB read cache, 128 MiB write log and default 8 MiB object batch. Astra has a 32 MiB demand cache and a separate 8 MiB publication cache. User-space caches start empty for each trial. We leave Linux page caches alone, so first-pass reads can hit cached object files.

The [EuroSys 2022 paper, section 4.5](https://asch.cz/pubs/22-eurosys.pdf#page=9) reports approximately 47,000 aggregate IOPS with 16 parallel virtual disks, queue depth 32 and a nine-server backend. Its [original kernel artifact](https://github.com/asch/dis) and that high-concurrency cluster are distinct from this single-machine comparison. The measurements here cannot establish which implementation would win the paper's experiment.

### Trace and timing

- Each batch comparison runs six rounds with seeds 4531 through 4536. Each engine appears twice in each position. Each trial starts from the same 64 MiB of deterministic, high-entropy bytes, with a fresh client, backing directory and local cache. We run the opt-in Linux kernel mount suites for both Astra revisions outside the timings.
- The [trace](../scripts/lsvd_lab/workload.py) divides the image into four 16 MiB regions. Within each, the client touches one aligned block per 128 KiB page in shuffled order. It reads 128 blocks of 4 KiB, repeats the addresses, then does both passes with 16 KiB blocks in a separate region. It overwrites 128 blocks of 4 KiB and 128 blocks of 16 KiB in the other two regions. Finally it overwrites one 4 KiB block at offset zero 128 times with different bytes.
- `wall_ns` covers each batch of calls. Per-call p50, p95 and p99 use nearest rank. The publication time, `published_ns`, adds the flush and common guest `syncfs` to the write batch. The lab extends the Astra flush to call the real local `fsync` and then `synchronize(force=True)` with the background publisher disabled. LSVD uses [rbd_flush](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/liblsvd.cc#L117-L125). Its local [file backend](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/file_backend.cc#L81-L101) closes the written file without an explicit disk flush. The common `syncfs` covers the entire guest filesystem and is susceptible to unrelated guest I/O.
- The [harness](../scripts/lsvd_lab/guest.py) compares every timed read to the oracle. After each write batch it copies only the backing objects **before closing the writer**, checks two positions through the open handle, and later reopens the copy in a new process with no saved journal or caches. That process verifies all 64 MiB against the expected SHA-256. The controller independently recomputes three expected digests per seed and checks all 54 observations per six-round comparison. A missing result, incorrect order, or mismatched byte fails the run. Setup, teardown, object copies, checks and data generation are outside the timers. This excludes the [two-second wait built into LSVD close](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/liblsvd.cc#L46-L55).
- `store_growth_bytes` is the change in the sum of regular file lengths under each object store at that barrier. It includes stored metadata and excludes client caches, journals, unrelated staging, later checkpoints and garbage collection. Physical device writes, long-term retention and cloud bills require separate measurement. Astra's received-byte counters cover file payloads fetched by the drive. They exclude protocol overhead and reads performed inside the gateway.

### Durability boundaries

The [recovery probe](../scripts/lsvd_lab/recovery.py) runs outside the benchmark. It writes 4 KiB, reads the dirty bytes, applies the selected local barrier and kills the Astra FUSE daemon with `SIGKILL`. It reopens the same private journal and verifies both bytes and pending state while the gateway branch remains unchanged. A local sync protects against the tested daemon crash. This experiment cannot establish survival of power loss or a lost machine.

An ordinary Linux write can still be in memory when the call returns. The Linux combiner buffers up to 256 requests or 1 MiB of changed payload. Each local barrier records ordered dirty extents together in a SQLite FULL transaction, preserving gaps against the original immutable pin. Until the gateway publishes the edit, another machine may still see an older version. LSVD write returns use its own write-log path. Use the full publication rows to compare end-to-end batch cost.

## Reproduction

Check the recorded evidence locally with Python 3.10 or newer. These commands require no Boat account.

```sh
python3 -IB tests/test_lsvd_lab.py
lab=scripts/lsvd_lab
first=docs/benchmarks/lsvd-boat.json
second=docs/benchmarks/lsvd-boat-replicate.json
python3 "$lab/sync_report.py" docs/benchmarks/lsvd-sync-tcp.json \
  --svg /tmp/lsvd-sync-tcp.svg --reverse docs/benchmarks/lsvd-sync-tcp-reverse.json
python3 "$lab/sync_report.py" docs/benchmarks/lsvd-sync-dac16fa.json
python3 "$lab/report.py" docs/benchmarks/lsvd-boat-tcp.json
python3 "$lab/report.py" docs/benchmarks/lsvd-boat-dac16fa.json
python3 "$lab/report.py" "$first" --replicate "$second"
python3 "$lab/plot.py" "$first" /tmp/lsvd-boat.svg --replicate "$second"
```

For a fresh run, use trusted local commits and the authenticated Boat CLI described in [TEST-LAB.md](TEST-LAB.md). Each invocation **starts one billable, disposable guest**. Run once for an individual comparison or twice to replicate it. It exports the two named Git revisions, fetches only the pinned upstream LSVD revision and sends an explicit list of benchmark files. It uses no inherited guest environment, snapshots, real bucket or cloud storage keys. The controller verifies archive digests and Git IDs before building, downloads results under `test-results/astra-*/`, and stops its own guest on exit. After an interrupted launch check the printed run label with `boat list`. The guest TTL is one hour.

```sh
python3 scripts/lsvd_lab/boat.py --new --rounds 6 --reverse-barriers --profile \
  --baseline 8e5865d9788b46e14788bb090ca9926fd962f0f3 \
  --candidate 25aa1a1978d78da1a910c7365d769903bf23f129
```

The default baseline is `52441c9527d3200854b5ed26dea161d0cd575314`. To reproduce the earlier controls, substitute that revision and choose one of these candidates.

| Candidate | Options | Experiment |
| --- | --- | --- |
| `dac16fa70e5dc34cd7e7b550ea697ff5efb39f23` | `--barriers --profile` | Single-write timing, batch comparison and diagnostic |
| `71baa86f590e9119f65cfaafea9eee8920f16765` | `--profile` | Replicated batch comparison and diagnostic |

`--barriers` runs the per-write probe before the batches and stores `barriers.json`. The `--reverse-barriers` option does the same and also writes `barriers-reverse.json` after the batches and recovery probes. In the reverse file, the revision labels switch with execution order. The report checks source, binary and harness digests against their swapped positions before comparing the results. LSVD runs first in both per-write probes. The six full batch rounds balance engine order independently.

`results.json` contains per-round counters, archive and executable digests, recovery results and guest details. The optional [profiler](../scripts/lsvd_lab/profile_drive.py) runs afterward in separate processes. It replays seed 4531 directly through the Astra operations object, recording time in the innermost active client call. It separately verifies a full image after publication. This isolates SQLite transaction exit, dirty-byte insertion and HTTP waits without installing instrumentation inside the timed FUSE trials. The extra run omits kernel overhead and has its own timing overhead. Use its figures to find bottlenecks, without adding them to the benchmark totals.

## Next work

1. **Reduce the cost of publication.** The 25aa1a1 diagnostic identifies the native patch operation as the next large component. Measure process startup, object lookup, verification, repacking and conditional ref update separately. Test returning an authenticated tree delta with the patch receipt to avoid reloading the tree. Preserve idempotent replay of a lost response, rejection of stale parents and crash-safe local journal transitions. Check every improvement against individual publications and batched updates.
2. **Reduce object growth on scattered writes.** The current [frame patching](PATCHES.md) can rewrite much of a 128 KiB frame for a 4 KiB edit. Prototype immutable segments containing only dirty extents, with a bounded per-file index and an explicit compaction budget. Measure both the extra reads needed to reconstruct a file and retained bytes across repeated saves. Check older pins, truncation, metadata limits and recovery before adopting any format change.
3. **Lower the cost of an initial read.** Profile native range verification, payload size and round trips on an idle client. Test request-sized ranges and adaptive read-ahead against random seeks, contiguous video playback and repeated reads. Keep the pinned content and integrity checks.
4. **Raise the comparison bar.** Repeat with data larger than cache, bounded queue depths above one, sustained journaling and compaction, separate clients and equivalent remote stores. Measure create, rename, unlink, open-handle and directory workloads with real filesystems. A block device by itself cannot validate those semantics. Keep process-crash probes and add disk-full, lost-response and host power-loss recovery checks.

For a performance claim, compare the same publication boundary, present both timing distributions and count paired wins. A speedup on one cached or buffered trace cannot establish an overall filesystem win.
