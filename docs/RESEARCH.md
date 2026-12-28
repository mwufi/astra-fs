# What kind of filesystem should agents share?

Research and implementation notes, 28 December 2026. The [original design study](DriftFS-Blood-Research.html) documents the starting point. This review compares public semantics and tests decisions against Astra’s own workloads. It draws no conclusions about competitors’ unpublished implementations or relative performance.

**Astra is a branchable, object-backed workspace for tools.** A coordinator pins the inputs to a task. Agents explore independent changes through ordinary files or MCP. The coordinator can reject all attempts, promote a single answer, or assemble several proposals, test them together and publish exactly those bytes. A pinned input stays reproducible when another machine advances a branch.

The [Mac streaming study](research/MAC-STREAMING.md) applies that model to movies, Finder and remote storage. The [live trial](CLOUD-VIDEO.md) compares exact frame seeks on a 2.15 GB source and an optional lower-bitrate version.

That model works for code, simulations and scenes. Three different needs can arise in the same agent run.

| Need | What the agent should get | Boundary today |
| --- | --- | --- |
| Explore alternatives | A cheap fork, a private local overlay and a verified proposal | Linux FUSE or explicit edits. A branch is a name in a shared store. Credential isolation needs a trusted operator. |
| Continue after interruption | A known local checkpoint, a published commit, and the ability to resume from a cursor | File and directory sync checkpoint the local spool. Clean unmount attempts publication. Process memory, open sockets, external side effects and tool intent are outside the snapshot. |
| Collaborate | A shared working directory and a way to review a frozen result | [Live Mac](FINDER.md) and [Linux](LIVE-MOUNT.md) clients publish journaled edits and follow a branch. [Snapshot mounts](STREAM.md) retain their original ID. An agent can still submit a candidate for testing and conditional promotion. |

The [Smol Machines comparison](research/SMOL-MACHINES.md) distinguishes mounted sharing, machine snapshots and revision review. The [three-client exercise](RESULTS.md#live-mounts) tested publication and visibility using two Linux guests and a separate Mac volume. The experiment used temporary infrastructure.

## Design choices from other systems

| Evidence | Decision for Astra |
| --- | --- |
| Space documents [in-memory acknowledgement of write, close and Linux fsync](https://docs.spacefs.com/cli/durability/) and [visibility across mounts after upload](https://docs.spacefs.com/cli/compatibility/). | Name the acknowledgement boundary. Use [local checkpoints](RECOVERY.md), one explicit publication and pinned readers. Test stale writers against a second machine. |
| LayerFS documents [non-overlapping text merges and a fresh merge destination](https://layerfs.ai/docs/concepts/merging/) and [publishing branches](https://layerfs.ai/docs/concepts/branch/). [GitHub’s merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) checks an assembled result against the current target and earlier queued work. | Keep both proposals, compose on a review branch, test there and [promote the exact ID](REVIEW.md). Astra currently treats divergent edits to one path as a conflict, including binary scenes. |
| [lakeFS internals](https://docs.lakefs.io/concepts/internals/) separate immutable data from version metadata. [Branch protection](https://docs.lakefs.io/guides/protect-branches/) adds an enforcement point for review. | Keep fork and promotion cheap. The next step is a credentialed broker that can prevent direct branch writes, even by an agent that ignores its instructions. |
| [Turso AgentFS](https://docs.turso.tech/agentfs/introduction) uses SQLite and provides [a queryable record of tools and changes](https://docs.turso.tech/agentfs/guides/auditing). | Astra’s `audit` checks object integrity and reachability. It cannot explain who ran a specific tool. Store an independent record of actors, policy and test evidence keyed by input and output IDs. |
| [JuiceFS caching](https://juicefs.com/docs/community/guide/cache/) describes close-to-open behavior. [OpenUSD payloads](https://openusd.org/release/glossary.html#usdglossary-payload) let applications defer composition of a subtree. | Define visibility and working sets independently. A frozen mount can fetch a file lazily. Only the application knows which mesh, texture or cache frame it will need. |

## Three experiments that changed the design

### A clean merge can break the application

The [coordination-avoidance paper](https://www.vldb.org/pvldb/vol8/p185-bailis.pdf#page=5) explains why valid changes from one ancestor can violate an invariant when combined. [STORM](https://arxiv.org/html/2605.20563v1#S2.SS1) tests versions of earlier reads before accepting a write. This matters when one agent changes an interface and another edits its consumer.

The [runnable example](REVIEW.md) upgrades a server and independently narrows the client’s supported protocol. Each proposal passes by itself and the path preview is clean. Their combination fails. A corrected pair passes. The example also moves the staging branch after approval and tests a stale destination.

This led to `promote ID --base ID` in 0.4. The coordinator can publish the tested snapshot without recomputing the merge. The first-parent restriction keeps existing change cursors usable. The [declared-input companion](READ-SETS.md) now checks explicit dependencies on immutable snapshots. Recording observed reads with documented coverage limits remains open. An observed file list cannot capture every semantic assumption, so keep the combined tests.

### Four alternatives, one accepted history

The [Yucca study](https://arxiv.org/html/2612.14394v1#S6.SS2) runs 25 generations with four alternatives per step on eight software engineering tasks. We used that branching pattern in a [generated table-edit exercise](../scripts/exploration_fixture.py). This is a storage test with deterministic data and four concurrent workers. It has no language model inference or VM snapshot timing.

All 100 alternatives remained readable in staging. A release store with one branch had precisely 26 reachable commits including the original. All 75 rejected proposals remained outside release history. Both stores had zero detached objects at the end, and the release restored with staging disconnected.

In the [paired test](benchmarks/exploration-04.json), in-store promotion of a single child took seven logical reads and one 64-byte conditional write in every round. In round 25 it read 66,821 bytes. Mirroring the same accepted ID to a second store read 1,734,254 bytes across 156 logical reads because it rechecked history. Keep independent backups. Incremental mirroring and retention of abandoned trials are separate [roadmap](ROADMAP.md) items.

### Sparse paths, sparse data and useful assets

[Git’s sparse index](https://git-scm.com/docs/sparse-index) and [partial clone](https://git-scm.com/docs/partial-clone) address different costs. [Xet reconstruction](https://huggingface.co/docs/xet/en/file-reconstruction) groups contiguous chunks in larger objects. A path filter alone can still visit every metadata page or download an entire shared pack. An application can open a scene while silently omitting a missing library.

We measured all three failure modes. The result was selective metadata loading, coalescing adjacent verified ranges, aligning mount buffers to chunk-relative frames, and a [Blender dependency scanner](../scripts/blender_inputs.py) tested by an actual offline render. See [measurements and usage](ASSETS.md) and the detailed studies on [path selection](research/SPARSE.md), [chunk retrieval and edits](research/CHUNKS.md) and [Blender, USD and external assets](research/BLENDER.md).

## What to measure next

- **First useful result.** [AgentENV](https://arxiv.org/html/2612.35218v1#S2.SS2.SSS1) reports a median 0.44 MiB disk delta across 1,200 adjacent snapshot pairs. Its cold-start experiment found naive demand loading increased tool time by 1.39× at p50 and 2.71× at p90. These are paper-specific results. Measure project open, first successful test, time to first correct render, bytes through idle and p95 task time under controlled latency. [Slacker](https://www.usenix.org/conference/fast16/technical-sessions/presentation/harter) and [Lambda’s on-demand loading](https://www.usenix.org/conference/atc23/presentation/brooker) motivate task-specific prefetch and shared immutable reads.
- **Failure boundaries.** The [microVM AgentFS paper](https://arxiv.org/html/2612.33321v1#S4.SS2), a separate project from Turso, distinguishes process termination from device power loss. [PromptCrash](https://arxiv.org/html/2612.18011v1#S4.SS4) reports 20 remaining failures with tool-call snapshots among 185 cold-restart bugs. Test application invariants after recovery, record externally acknowledged checkpoints and require independent disk-loss and power-loss testing.
- **Large saves.** [FastCDC](https://www.usenix.org/conference/atc16/technical-sessions/presentation/xia) motivates measuring deduplication after insertions. Astra uses its own normalized Gear profile. Track logical reuse, origin verification reads, new uploads and local spool writes separately. A file rewritten via temporary rename presents a different input from an in-place edit.
- **Representative traces.** The [agent filesystem survey](https://arxiv.org/abs/2612.31379) maps competing architectural choices. Before changing defaults, compare generated workloads with consented, sanitized traces of real builds, environment setup, package installation and asset processing. Record failures as well as percentiles.
