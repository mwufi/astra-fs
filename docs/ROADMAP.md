# Astra FS roadmap for agent workspaces

A trusted team can share one versioned workspace across Linux workers and Mac reviewers. Each task needs a reproducible starting point, bounded access to selected inputs, a place to publish results and a reviewable proposal. A reviewer should be able to open a single frame of a large render and approve exactly the bytes that passed testing.

The [design review](RESEARCH.md) separates reproducible workspaces, agent execution records and live collaboration. [Measured Blender workloads](ASSETS.md) make large binary projects part of the acceptance criteria.

## 0.7.3 working-folder path

The Mac app can keep an ordinary APFS working folder and publish changes in the background. An editor reads and saves local files at local filesystem speed. The separate Finder drive serves on-demand ranges when keeping the whole original locally would be wasteful. A local save and peer-visible publication are separate events; check a fresh peer before removing the source. The [paired Mac measurements](benchmarks/working-folder.md) and [2 GiB sparse seek matrix](benchmarks/working-seeks.md) report those paths separately.

The default working-folder limit defers incoming files above 32 MiB without creating placeholders. The folder excludes dot paths and protected names, and visible links can block sync. It does not give Git metadata, pnpm trees, Keynote bundles or a video editor's live project database a complete project-wide atomic handoff. The [linked working-folder plan](LINKED-WORKING-FOLDERS.md) defines the next version's dependency-tree contract. One selected folder syncs at a time and no automatic eviction is enabled. The [Finder guide](FINDER.md) explains the available choices.

| Production task | Measured control or failure | Acceptance target |
| --- | --- | --- |
| Branch rollback and recovery | A restored older valid head could replace a newer Mac copy. The [strict drill](../tests/drill_sync_restore.py) reproduces it. | Prove first-parent continuity before local recovery, retain uncertain upload records, and stop on unprovable history. Repeat on native Blood and a second client. |
| Large workspace publication | One 1 KiB edit in a synthetic 10,000-file workspace took 768 ms end to end, including about 497 ms in the first native Blood commit response. | Update only affected metadata pages. In the same 10,000-file benchmark, target four logical writes, median native publication below 100 ms and p95 below 150 ms. |
| Active render and small save | Hashing a changing 2 GiB file can delay unrelated small edits. A separate [scan-deferral prototype](CONTENT-STAGING-V2.md) is under validation. | Publish a 4 KiB edit while the render changes, without hashing the render, and verify it on a fresh peer. |
| Closed render and small save | The current upload binds 2 GiB content transfer to one branch head, so a new small save can wait behind it. | [Stage content independently](CONTENT-STAGING-V2.md), then use a short conditional metadata commit. Prove the small save reaches a peer before the render in five alternating trials, with p95 below one second on Boat loopback. |
| 100,000-file projects | Warm recursive scans, ledger reads and whole-tree metadata loading scale with total entries; a 32 MiB metadata response can reject a deep tree before sync starts. | Introduce indexed changes, lazy metadata pages and bounded reconciliation. Report initial hydrate, single edit, p50/p95 local operations, CPU, RSS and store bytes at 1k, 10k and 100k entries. |
| User-owned storage and onboarding | Private R2 and an invite-only identity service are separate. A signed-in Mac still needs a device-local bucket credential. | Test passkey registration, revocation and recovery in a real Cloudflare Worker, then install a notarized Mac app. Keep bucket keys out of the identity service. |

The [production gates below](#production-rollout-gates) still apply to power loss, backups, real editors, notarization and provider durability. Local loopback measurements do not predict WAN latency or R2 cost.

## 0.7 and the storage experiment

**0.7.2 ships the [v1 drive](ARCHITECTURE.md).** For a linked regular file, `fsync` confirms that pending writes reached the local journal. The background publisher advances a branch conditionally, one file at a time. Each successful publication still creates a snapshot. For a reproducible build or review, verify the published commit on a fresh reader and give everyone that ID. A read-only [live branch](LIVE-MOUNT.md) keeps following changes.

| Workload | Available evidence | Gate for a new default |
| --- | --- | --- |
| Git and agent worktrees | Use [local sparse worktrees](benchmarks/worktree-cost.md) or mount a [pinned tree](benchmarks/monorepo-v2-git.md) for review. Keep Git metadata and active builds local. [Archive idle dependencies](benchmarks/r2-mac-folder.json) separately. A [mounted Git directory](benchmarks/monorepo-ed66df8.md) hit an intermittent temporary-file failure during commit. | Reproduce and fix that failure. Verify locks, renames, clean status and object integrity across competing checkouts. Measure cold and warm metadata calls separately on pins and live branches. |
| Scene and asset work | [Scene working set](benchmarks/workset-ed66df8.md), [Blender lab](ASSETS.md) | Verify actual linked assets on a fresh renderer. Match output, support competing edits and prove old pins still restore. |
| Video review and editing | A [local movie review](../examples/video-team/README.md) preserved old frames across a scoped merge of a clip and sample playlist. [R2 seek](benchmarks/r2-mac-seek.json) and [scrub traces](benchmarks/scrub-mac.md) measure separate workloads. | Assign one editor per project and keep its database local. Test actual editors, locks, dropped frames and repeated seeks under eviction and contention. Measure player delivery, gateway traffic and backing reads separately. |
| Durability and sharing | [Astra and LSVD](benchmarks/lsvd-layer.md), [native log](../labs/layer/README.md), [portable edits](../labs/layer_sync/pack.md) | Verify single-file and batch flushes, publication to object storage, replay after interrupted writes, rolling checkpoints and recovery from power failure as separate outcomes. |

### File identity and optional history

The v1 drive [checks up to 32 first-parent steps](LIVE-MOUNT.md#when-a-peer-changes-a-file) after missed updates. A longer gap can invalidate an unchanged handle and move a draft to a conflict copy. A single-commit replacement with an identical file record can escape detection.

- **Identity.** The [v2 model and standalone Blood codec](../labs/layer/identity/README.md) propose a birth serial preserved through rename and a write revision that advances even for identical bytes. The codec stores 1–19 bytes per file, excluding the workspace epoch and allocator state. No current mount uses it. Before adoption, prove atomic allocation across crashes and competing writers, prevent reuse after rollback and reconcile pending v1 drafts during migration.
- **History.** In the fixed-length layer experiment, ordinary sync makes no requests for [optional named pins](../labs/layer_sync/history.md). Each pin records a published APACK01 digest. A cold restore still needs the original base and every pack through that digest. The [offline checkpoint](../labs/layer_sync/checkpoint.md) builds a separate base. Live readers stay on the original chain and all old packs remain in place. Prove safe switchover and independent recovery of current and pinned states before retiring any data.

## 0.6.0 review build

The [recorded Build 11 checks](RESULTS.md#build-11-with-writable-finder-and-cloud-agents) cover two Linux workers and a Mac on one branch, an actual Finder Favorite after an update, and a separate 2.15 GB video handoff. The [Smol Machines comparison](research/SMOL-MACHINES.md) explains how this fits alongside immutable review. The application can work locally or connect to an existing remote gateway. A local workspace consumes local storage.

| Workstream | Delivered behavior | Remaining production gate |
| --- | --- | --- |
| Finder | Regular writable files at a stable [Favorite](FINDER.md), read-only history, on-demand ranges and an optional [offline folder](FINDER.md#keep-an-offline-working-copy). | Qualify mount, sleep, eject and reconnect on real Macs with editors, Finder and Quick Look open. Reproduce and prevent the observed stalled kernel eject. |
| Finder Locations | [Swift 6 host and File Provider extension](FINDER-LOCATIONS.md) with range reads, identity history, conditional writes and a signed-domain test plan. | Verify installation and updates with a real team, shared Keychain, supported versions of macOS, OS-level eviction, external renames, restart and recovery of pending edits. |
| Cloud agents | [Live FUSE mounts](LIVE-MOUNT.md), [two-way folder sync](SYNC.md) and [conditional publication with a rename](AGENT-KIT.md#rename-and-replace-in-one-commit). | Exercise large shared directories with worker churn, prolonged partitions, overlapping renames and stale open files. |
| Sparse writes | The journal preserves byte ranges through a restart. The gateway reports pack reads and writes separately from patch payload. | Reduce backend read and write amplification. Bound local staging space during long offline periods. |
| Recovery | Recover uncertain saves, preserve divergent edits and report conflict siblings. [Eight writers](TEST-LAB.md#concurrent-writers-without-a-mount) converged after 128 queued saves. | Document and test every failure boundary for create, replace, rename, remove and remount. Regular-file renames now use bounded history. Directory moves and ambiguous outcomes can still require manual reconciliation. |
| Video | [Seek a 2.15 GB original through a normal file path](CLOUD-VIDEO.md#build-11-handoff). Measure [AVPlayer and Quick Look](PLAYBACK.md#regular-files-in-macos). Show unique and repeated transfer bytes in the app. | Measure sustained playback in several applications, across representative networks and after cache eviction. |

## 0.5.0 historical build

The [verification record](RESULTS.md) ties the evidence to specific commits. The [media run](CLOUD-VIDEO.md) separates source integrity, seek accuracy, playback time and byte counts. A personal workspace uses the Mac’s disk. The cloud path requires an operator-managed gateway with a durable store for as long as its versions should remain available.

| Workstream | Delivered behavior | Repeatable check |
| --- | --- | --- |
| Mac desktop | Local sample, HTTPS workspace access, history, pinned links, previews and explicit transfers. Finder can mount a read-only view. | [Build and verify the app](MAC-BUILD.md). Verify a pinned [Finder link](FINDER.md) reads a range without fetching the full movie. |
| Media | An optional worker-side viewing copy, exact timestamp links, quality selection and cumulative body counts. | Generate a [2 GiB movie on Boat](CLOUD-VIDEO.md#reproduce), verify two frame numbers and restore the original independently. |
| Cloud worker | Git-like metadata clone, selected pull, byte budgets, conditional upload, resumable blocks and receipts. No bucket keys on the worker. | Use the [agent kit](AGENT-KIT.md). Exercise lost responses, interrupted transfer, stale edits and [review of a two-commit render](VIDEO-PUBLISH.md) in `tests/test_astra_cli.py`. |
| Access | Expiring branch and directory write grants, token rotation and revocation. All clients share one read audience. | [Gateway operations](GATEWAY-OPS.md) tests include TLS upload, range reads, denied writes and revocation on an existing connection. |
| Data integrity | Storage compatibility probe, vault capture and audited offline restoration of visible branch histories. | Run the [storage checks](STORAGE-CHECK.md) in an isolated prefix, then restore the [backup](BACKUPS.md) in a clean environment. |
| Task inputs | Preflight transfer estimates, declared inputs, missing-name and directory dependencies, offline Blender sequence checks. | Run a [sparse agent job](TASKS.md) and the [three-frame Blender test](BLENDER-SEQUENCE.md). |
| Distribution | The tested Linux package and a separate agent kit share the pinned revision. The Mac installer includes Apple silicon and Intel binaries. | Verify [archive manifests](TEST-LAB.md#package-a-verified-linux-build) and run the installed clients on each intended platform. |

## Production rollout gates

1. **Personal use on a Mac.** Start with the local sample. Test restoration from an independent backup before keeping the only copy of valuable files here. The local helper needs Python and SQLite. Confirm the branch and write scope before editing. Close open files before ejecting.
2. **A private team sharing one read audience.** Qualify the chosen provider, workload credentials, operating system, TLS renewal, disk capacity, alerts and recovery process. Run a multi-day load and restart trial against the actual service. Record storage cost, peak staging, lost responses, sustained playback and restore time. Keep review and worker authority separate.
3. **Distribution beyond a development Mac.** Build and notarize with the operator’s Developer ID. Test fresh installs, upgrades and removal on Apple silicon and Intel, supported OS versions, a clean Keychain and a machine without Python. Validate that a rejected app or helper never requests credentials.
4. **Independent or mutually untrusted customers.** Keep workspaces isolated today. Per-file read policies, metering, contention controls and tenant isolation need implementation and validation before combining read audiences.

## 0.4.0 acceptance matrix

| Workstream | Delivered behavior | Repeatable check |
| --- | --- | --- |
| Native engine | Blood CLI, DriftFS v1 interoperability, bounded file capture, exact range and frame verification | Native tests, `tests/compat.py`, `tests/test_agents.py` |
| Workspace edits | Sparse checkout, atomic manifests, file and directory rename, links and mode changes | [Apply](APPLY.md), `tests/test_apply.py` |
| Coordination | Pinned proposals, path grants, review-branch integration, promotion of exact tested IDs and resumable history | [Workflow](WORKFLOWS.md), `scripts/agents_demo.py`, `tests/test_promote.py`, `tests/two_clients.py` |
| Agent tools | Read-only by default, optional writes to one operator-selected branch and directory, bounded binary reads and writes | [MCP](MCP.md), `tests/test_mcp.py`, `tests/mcp_s3.py` |
| Read performance | One pinned native process per mount, verified ranges, optional dense prefetch and private cache budgets | [Reader](STREAM.md), [cache](CACHE.md), `scripts/mount_fixture.py` |
| Sparse assets | Projected v1 pages, verified range coalescing, duplicate suppression and chunk-aligned mount caching | `tests/test_selection.py`, `tests/test_sparse.py`, `scripts/sparse_fixture.py` |
| Blender experiment | Read-only dependency scanner, linked libraries, external images, explicit unresolved inputs and offline pixel tests | [Experiment](ASSETS.md), `tests/blender_inputs.py`, `tests/blender_render.py` |
| Linux applications | Kernel FUSE, editor saves, file handles, append, Linux rename flags, Git and SQLite | `tests/live_posix.py`, `tests/live_randomized.py` |
| Recovery | Copy-on-write sync checkpoints, validated spool recovery, explicit stale-write handling and candidate IDs on ambiguous publication | [Recovery](RECOVERY.md), `tests/live_recovery.py`, `tests/s3_faults.py`, `tests/full_disk.sh` |
| Backup | Origin verification, both-parent traversal, read-only reachability estimates and fast-forward mirrors | `verify --history`, `audit --inventory`, `mirror` and an independent restore |
| Lab | Pinned source export, matching builds on two disposable Boat guests, loopback fault injection, private disk-backed S3 service | [Test lab](TEST-LAB.md), `scripts/boat-lab.py` |

These checks target trusted writers, immutable snapshots and local Linux tools. They do not establish provider-specific durability, access control for hostile tenants, universal POSIX compatibility or live coherence across machines.

## Companion tools introduced after 0.4

The [sparse task](TASKS.md) combines the [budget planner](CHECKOUT-PLAN.md) and [declared inputs](READ-SETS.md) with the native CLI. The planner predicts cold logical transfers for exact files. A task can now flag changed file versions, previously missing files and directory listings before approval. A [multi-frame Blender exercise](BLENDER-SEQUENCE.md) verifies declared image sequence dependencies. These additions were tested separately with the 0.4 binary and are included in the 0.5 source tree.

## Next releases

The rows within each stage can proceed independently unless a dependency is stated. Keep readers compatible with v1 fixtures. Any change to the encoded format needs a versioned reader, migration test, dry run and documented downgrade path.

### Near-term work

These workstreams can proceed in parallel. Treat the acceptance tests as release gates.

| Team | Next work | Acceptance |
| --- | --- | --- |
| Coordination | Teach mounted sessions to record observed inputs, including missing names and directory listings. Compare observations to explicit declarations and report blind spots. | Reproduce [the incompatible pair](REVIEW.md) and a changed include directory. Invalidate stale evidence before promotion. Keep the combined test for contracts the filesystem cannot observe. |
| Storage | Index cumulative chunk offsets in Blood and deduplicate simultaneous frame reads within one authorized cache. Enforce transfer budgets at the native reader, including preflight and concurrent operations, and compare them with planner estimates. | One cold frame fetch per simultaneous identical miss. Verified failures reach every waiter. Unrelated tasks never see cached bytes outside their grants. Preserve dense build throughput. |
| Assets | Extend the declared sequence example to nested libraries, UDIM tiles, frame remapping, renderer options and cache dependencies. Separate declared, observed and unresolved inputs. | A full and disconnected partial render agree for every frame of a short test sequence. A missing texture or late cache frame fails readiness. Omitted assets survive edits and promotion. |
| Tooling | Exercise [native range edits](PATCHES.md) across interrupted truncation and enforce a local spool quota. | Measure one changed vertex and one 4 KiB in-place patch separately. Report all reads, writes, local bytes and restore equality. Preserve integrity checks and fail on a changed base. |

### 1. Qualify storage and recovery

| Owner | Work | Exit criterion |
| --- | --- | --- |
| Storage | Exercise the exact same two-client suite against a dedicated AWS S3 prefix and a second independently operated provider. Record region, SDK, consistency, range, retry and request-cost behavior. | Both peers agree on every acknowledged head, exactly one compare-and-swap wins and a cold restore passes after losing a publication response. Unsupported conditionals fail closed. |
| Reliability | Add a persistent-disk crash lab covering power loss, guest reboot and interrupted replication. Record the last successful sync outside the guest. | Every recovered namespace matches a complete checkpoint. No acknowledged edit disappears after an ordinary process crash. Document separately what survives disk loss. |
| Backup | Add incremental mirror negotiation and resumable transfer manifests. | Interrupt at each transfer stage and resume with no premature destination ref. Restore on a clean machine with the source offline and verify both parents of every merge. |
| Release | Lock transitive adapter dependencies, record binary provenance and build against a tested Linux compatibility matrix. | Independent builders reproduce the release hash, run the packaged demo and verify an offline checkout with no compiler installed. |

### 2. Isolate agents and control retention

| Owner | Work | Exit criterion |
| --- | --- | --- |
| Access | Extend gateway write grants with isolated read scopes and cumulative byte budgets. Preserve separate reviewer authority and make in-flight revocation semantics explicit. | A revoked or expired session cannot begin another read or publication. Cross-task tests cover history, paths, links, logs and cached data. A worker cannot move a protected branch. |
| Review | Bind test evidence and reviewer approval to the exact base, proposal IDs, path grants and policy version. Add durable request IDs for retry reconciliation. | A changed plan, moved base or replay with different content cannot publish. A successful request with a lost response can be resolved without duplicating history. |
| Integrity | Add authenticated branch history, rollback detection and private storage using maintained, audited libraries. Define key rotation and recovery. | Clients reject unauthorized branch moves and recover historical data across rotation. Operator docs cover backup keys and revocation. |
| Retention | Build a pin registry for readers, workers, spools and backups. Introduce writer fencing and grace periods before any remote deletion. | Simulated sweeps retain every live root through races, restarts and delayed clients. Real deletion remains disabled until an independent backup restore passes and an operator opts in. |

### 3. Scale the filesystem

| Owner | Work | Exit criterion |
| --- | --- | --- |
| Metadata | Replace eager whole-tree mount loading with lazy directory pages. Add indexed change cursors and efficient ancestry queries. | On a one-million-entry fixture, measure peak RSS, mount latency, page GETs and p50/p95 lookup time. Cold first-file access and cursor catch-up avoid scanning unrelated entries or complete history. |
| Writes | Add partial copy-on-write extents for large files and incremental checkpoint manifests. | A 4 KiB edit in a multi-gigabyte file rewrites bounded extents. Crash and truncation tests restore exact bytes and modes across every checkpoint boundary. |
| Reads | Evaluate bounded parallel ranges and adaptive prefetch under explicit I/O budgets. | Compare dense, sparse and mixed real builds with the current control. Report bytes, request counts, compiler wall time and tail latency. Sparse workloads stay within their configured byte budgets. |
| Linux | Improve unlinked-handle metadata, locks, permissions and directory semantics. Decide on hard links, sparse files, ACLs and xattrs before changing v1. | Publish a per-operation compatibility matrix. Exercise multiple editors, Git worktrees, SQLite, language toolchains and a documented subset of filesystem conformance tests. Unsupported operations fail explicitly. |

### 4. Qualify live collaboration

Keep pinned snapshots reproducible. Live sessions currently poll the branch. Evaluate ordered notifications, reconnectable cursors, explicit lease expiry and cache invalidation. Verify the separate guarantees of a journaled write, a gateway acknowledgement and a clean shutdown. This work depends on authenticated sessions and qualified recovery.

Release only after partition, duplicate-delivery, concurrent rename and reconnect tests show one agreed order with no lost acknowledged write. A pinned reader must remain byte-identical throughout. Include history export and an escape path to a standalone v1 snapshot.

## Per-change review

Use the [lab procedure](TEST-LAB.md) on a trusted commit. Reproduce correctness issues before optimizing. Record commands, environment, raw evidence and an independent restore. Keep destructive experiments and credentials outside agent workspaces. A narrow measurement on one backend should remain labeled with that workload and backend.
