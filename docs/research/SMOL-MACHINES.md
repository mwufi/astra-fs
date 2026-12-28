# What Astra should learn from Smol Machines

28 December 2026 · [Astra design review](../RESEARCH.md) · [Measured workloads](../RESULTS.md)

A render agent should save a file in its working directory and let the reviewer open it in Finder. A coordinator needs a second property. The exact file the reviewer saw must remain available if the agent saves again. Astra supports both by separating a live branch from a pinned revision.

## What the comparison measures

[BinBin’s benchmark post](https://x.com/binsquares/status/2137571776481956162) compares Smol Machines with Archil and JuiceFS. The [published figures](https://pbs.twimg.com/media/Han7CaLaYAA9FgZ.png?name=orig) vary by workload. Smol reports a faster small-file creation run and higher random I/O rates. Archil reports better numbers for some cold Git and sequential reads in that table. These are vendor measurements of different systems. The [original announcement](https://x.com/binsquares/status/2137400634269925827) describes a 1 PiB filesystem. Neither the capacity claim nor the performance ranking has been independently established here. None of those runs includes Astra.

The [Smol runtime](https://github.com/smol-machines/smolvm) provides isolated machines. Its [cloud storage documentation](https://smolmachines.com/docs/cloud/lifecycle-storage-networking) distinguishes machine storage from a shared filesystem with an independent lifetime. In particular, attaching a shared filesystem affects whether that machine can be paused or branched. Treat a branch of files and a snapshot of running processes as different operations.

## Shared work and reviewed work

The Smol column summarizes the [published filesystem semantics](https://smolmachines.com/docs/cloud/lifecycle-storage-networking). The Astra column describes the 0.6 review branch.

| Task | Smol Machines | Astra FS |
| --- | --- | --- |
| Share a project | Attach to a machine and mount from macOS, Linux or Windows. Writes spread automatically on a scale of seconds. | [Finder](../FINDER.md) and [Linux FUSE](../LIVE-MOUNT.md) follow one gateway branch. An agent without FUSE can [sync selected ordinary files](../SYNC.md). Visibility follows publication and polling. |
| Edit concurrently | Save overlapping edits in a sibling. Optional exclusive writer mode. File locks remain local. | Compare the expected branch revision and file identity before publishing. Retain conflicting content in a sibling when possible. Names can require a retry. No distributed locks. |
| Work offline | Documented offline editing and later synchronization. | A fully copied selection is available offline. The mounts can reuse cached bytes and journal edits. A new uncached read or rename can require a connection. |
| Inspect a large asset | The benchmark gives disk speeds. It does not report transfer cost to reach a particular video frame. | The [Mac drive test](../CLOUD-VIDEO.md#mounted-file-and-cross-machine-edit) reads an indexed MP4 by its original path and verifies an embedded frame number. A [worker-side proxy](../VIDEO-PUBLISH.md) reduces playback bandwidth. |
| Recover or accept a revision | The documented default history window is 30 days with storage charged for retained data. | Preserve immutable parent history, test exact proposals, [promote a specific revision](../REVIEW.md) and [restore independently](../BACKUPS.md). The operator must plan retention, capacity and backups. |

## Design implications

The [LSVD paper](https://asch.cz/pubs/22-eurosys.pdf) describes a virtual disk using ordered logs in a client cache and object storage. The important experiment for Astra is to distinguish accepting a write locally, publishing it remotely and recovering it on another machine. These are separate durability boundaries. A successful write to a local journal does not protect against loss of the entire Mac before publication.

A useful comparison would fix the data, region, hardware, cache warmth, keyframe spacing, durability boundary and number of writers. It would measure the following for each product.

1. Time to open the project, first decoded frame after a distant seek, client bytes, storage reads and cache size.
2. Time from a closed file on one machine to visible bytes on another. Include a directory rename, an overlapping edit and a disconnect during acknowledgement.
3. Loss or duplication of acknowledged writes after process, machine and storage failures. Test a full restore into an empty environment.
4. Cold and warm Git status, many short file saves, a Blender project with linked libraries, and sequential reads and writes under the same limits.

For Astra, the [three-client run](../benchmarks/boat-06.json) already separates client patch traffic from backend work. A 10-byte edit rebuilt 16 MiB at the gateway. Smaller storage writes, failover tests and a seamless Mac eject are concrete next targets.
