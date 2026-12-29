# Files first, history on demand

Astra has two working implementations to distinguish here. The **v1 drive** serves ordinary files on the Mac and Linux and publishes versioned snapshots. The **experimental layer** serves fixed-length files on Linux and through a local binary protocol. It uses a separate log format and disposable data. Never point it at a live workspace.

## Why the comparison with LSVD matters

![Write, publication and sync paths for a single edit](benchmarks/architecture-45ef7a9.svg)

The [pinned LSVD implementation](https://github.com/CCI-MOC/lsvd-rbd/tree/a73bbe5d52f3375104fb2363775f1a81323e7852) exposes a virtual disk. A filesystem such as ext4 can supply filenames, directories, permissions and rename semantics above a block device. The [lab adapter](../scripts/lsvd_lab/driver.py) maps the file `volume` to the disk to measure byte I/O without adding that filesystem. It calls the C++ library’s write and flush interfaces. The [translator](https://github.com/CCI-MOC/lsvd-rbd/blob/a73bbe5d52f3375104fb2363775f1a81323e7852/src/translate.cc) batches writes, maps logical sectors to objects in memory and checkpoints the map. Giving two machines independent read/write mounts of one ordinary single-host filesystem would be unsafe.

Astra’s [live drive](LIVE-MOUNT.md) maps paths to inodes and holds open handles through filesystem mutations. The client can finish a local sync after the journal commits. The lab additionally forces publication. An authenticated loopback request checks the branch and runs a [Blood patch](PATCHES.md), verifying touched source frames, preserving unchanged locators, writing immutable data and metadata, then advancing the shared pointer conditionally. A racing writer cannot silently replace the winner. A confirmed publication updates the local view. The normal background publisher can combine several edits.

| Median for one 4 KiB edit | LSVD | Astra v1 |
| --- | ---: | ---: |
| Return from the write | 0.226 ms | 0.214 ms |
| Whole forced flush | 0.293 ms | 18.641 ms |
| ↳ Local filesystem journal inside Astra flush | — | 1.756 ms |
| ↳ Publish the updated branch inside Astra flush | — | 16.837 ms |
| Common guest `syncfs` | 1.407 ms | 0.975 ms |
| End to end | 1.973 ms | 20.009 ms |
| Backing object growth | 8,192 B | 27,446.5 B |

The [rotating run](benchmarks/lsvd-alternating-45ef7a9.json) used 32 addresses per size on one Boat guest with local object directories. Independent medians do not add. The experiment measures the work in those paths. It cannot assign all 16.837 ms to versioning. Data checks, running the writer, storage calls and ordering are part of publication too. A new reader verified the entire 64 MiB image from a copy taken before closing each writer, outside the timer. Neither cloud latency nor actual power loss is part of this result. See the [replay guide](../scripts/lsvd_lab/README.md).

### What the changes bought

- Removing delayed HTTP acknowledgments helped with the [first large latency gap](LSVD-BENCHMARK.md#how-long-until-a-single-write-is-published).
- Reusing verified sides of a frame reduced the median 4 KiB update’s backing growth from 152,900 to about 27,447 bytes. The gateway still verifies the old frame.
- [Parallel staging](benchmarks/lsvd-alternating-3a2eb62.svg) had no clear benefit. It remains a reproduction patch.
- [Verified receipts](benchmarks/lsvd-alternating-45ef7a9.svg) eliminated 128 tree reloads in the forward and reverse traces. Paired improvements were 3.19 ms at 4 KiB and 3.22 ms at 16 KiB. LSVD still finished first for 63 of 64 edits.

### Which system finishes first?

[Four paths on the same Boat guest](benchmarks/lsvd-layer.md) isolate the extra work. Through file `fsync` after a 4 KiB write, the LSVD adapter took 0.514 ms, the local Blood log took 1.402 ms and the v1 local journal took 1.520 ms. Forcing a v1 branch update took 21.492 ms including the write. LSVD won 63 of 64 paired file flushes across both sizes. Adding a guest-wide `syncfs` reversed 54 of 64 comparisons in favor of the Blood experiment. The device, flush policy and recovery inputs differ. Treat these as separate clocks. A crash test after a successful call checks process recovery. Testing power failure requires additional evidence.

![Which path completes a single file flush first](benchmarks/lsvd-layer-cd561f3-endpoints.svg)

A longer batch amortizes the constant cost of synchronization. Keep a benchmark for single saves alongside throughput and tail latency. Speeding up the journal alone cannot close the v1 publication gap.

## A smaller contract for the storage engine

![Proposed layers, use cases and development status](benchmarks/architecture-v2.svg)

Separate three events and let applications choose the one they need.

1. **Saved locally.** A write is visible immediately through the same mount. At a durability barrier the engine appends an ordered batch of changes and seals its tip. The log is recoverable on that machine. Another host may still have an earlier view.
2. **Shared.** A publisher encodes only the changes and conditional ancestry. It uploads an immutable batch, then atomically advances a shared generation. A peer verifies the parent chain and the base identity before applying edits. An ambiguous reply requires comparing the proposed ID with the current head. A stale writer must keep its changes and report the divergence. A reader with an older view sees a coherent generation until refresh.
3. **Kept as a version.** At the user’s request, pin a shared generation under a name. A higher layer can attach authorship, review notes, task IDs and branches. Pinning a view never requires rereading the entire mutable tree. A named pin must protect all data needed to recover that version. The distinction resembles [atomic filesystem snapshots](https://openzfs.github.io/openzfs-docs/man/master/8/zfs-snapshot.8.html) and [Git’s separate tree and commit objects](https://git-scm.com/book/en/v2/Git-Internals-Git-Objects).

An ordering number, the latest pointer, per-file identity and recovery state remain essential even when no one wants version history. Retaining every prior generation indefinitely would defeat that separation. A compactor must checkpoint before retiring old deltas, respect active readers, uploads, branches and pins, and verify recovery on a second client. No automatic destructive reclamation is enabled in this lab.

### What is executable now

- [Blood layer](../labs/layer) and [Linux adapter](../scripts/layer_mount.py). An immutable base per file, a page index of modified byte ranges and a checksummed append log shared by the writer’s inodes. The writer synchronizes the batch and expected tail with one file barrier. A fresh observer replays a consistent prefix. A fully covered read avoids a base-file read.
- [Portable transfer](../labs/layer_sync). The raw local log includes device and inode identities. Export logical edits into a separate object bound to a content fingerprint. The receiver verifies the bytes, ranges, parent sequence and base before replay. The publisher uses conditional object updates. These pieces are experimental and separate from the ordinary Mac R2 path.
- [Optional version pins](../labs/layer_sync/history.md) name already published content. Normal synchronization requires no calls to the pin namespace. The immutable chain still needs a bounded checkpoint and garbage collection protocol. Keep the lab separate from user data until every accepted head can be reconstructed from a cold start.

- [Checkpoint experiment](../labs/durablelog/RESTART.md). Measures recovery from a sealed prefix and a verified tail independently of the drive.
- **Limits.** The prototype covers existing fixed-length files. Current limits are 4 MiB per I/O, 65,536 edits and 128 MiB per log. The production address space, directories, truncate, locks, cross-machine fencing, log rotation, compaction and full crash recovery need separate qualification. Detection of a damaged suffix does not establish detection of a rollback of the entire workspace.

## Fit by workload

| Use case | Start with today | What to optimize and measure |
| --- | --- | --- |
| Coding in large repositories | Keep Git metadata, compilers and the active dependency tree local. Use [Git sparse checkout](https://git-scm.com/docs/git-sparse-checkout) for directories and [partial clone](https://git-scm.com/docs/partial-clone) for object transfer. Give agents isolated worktrees or pinned Astra branches. Archive quiet dependency trees with [copy, verify and restore](NODE-MODULES.md). | Cold and warm `git status`, directory walks, small-file create and rename, build latency and bytes fetched. Cache across worktrees using immutable identity. |
| Building a world from binary assets | Use Git or LFS for source compatibility. Start from a [pinned dependency set](ASSETS.md). A task that loads one scene can still read every linked library or texture it references. A single compressed asset may force a large decode. | Compare full checkout, dependency checkout and on-demand ranges. Measure time to a verified render, bytes, cold misses and edits preserved after a collision. Respect existing asset locks. |
| Sharing video | Put originals in [private R2](PRIVATE-R2.md), fetch ranges through Finder and use a [viewing copy](VIDEO-PUBLISH.md) when needed. Keep live editing databases, indexes, render caches and scratch space local. Give one editor ownership of each mutable project. | Cold seek latency, repeated scrubs, parallel readers, dropped frames and bytes per seek. Bound read-ahead, stop abandoned reads and verify ranges before reuse. |

### Measurements behind these choices

- **Code.** [A 1,026-file monorepo](benchmarks/monorepo-ed66df8.md) took 2.79 seconds on the first `git status`. A second status took 207 ms with no file payload, versus 9 ms on ext4. One fully mounted Git metadata trial returned `EAGAIN`. A [10,005-file generated dependency tree](benchmarks/r2-mac-folder.json) copied to private R2 in 30.9 seconds and restored to a fresh location in 6.7 seconds. This establishes an archival use case. It leaves a large gap for active builds.
- **Scenes.** [Selecting the nine dependencies](benchmarks/workset-ed66df8.md) of a synthetic shot cut logical store bytes by 90.4%. A repeat used the cache. [Git LFS](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-git-large-file-storage) provides object pointers. A project still needs dependency discovery, object availability and a way to read the selected assets. Actual Blender behavior depends on the file layout and renderer.
- **Video.** [A Mac reading a 2.15 GB movie on R2](benchmarks/r2-mac-seek.json) transferred 2.33 MB for a late frame, including metadata. [A separate synthetic trace](benchmarks/scrub-mac.md) cut continuous reads from 128 pack requests to 36 with read-ahead, while 12 short jumps rose from 6 to 10.5 MiB. Prefer demand reads until there is evidence of sustained playback.

A network-backed drive has finite local cache, journal and free space. Offline changes can fill that budget. The design must apply backpressure and surface a clear error while preserving the last confirmed state. Measure local recovery, publication, fresh-reader verification and optional history independently before switching a default.
