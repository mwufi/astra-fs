# Astra FS roadmap for agent workspaces

The first target is a trusted operator running many isolated coding tasks on Linux. Each task needs a reproducible starting point, cheap access to selected files, a place to save edits and a reviewable proposal. The coordinator needs to approve exactly what was tested, survive contention and recover work after failures.

## 0.3.0 acceptance matrix

| Workstream | Delivered behavior | Repeatable check |
| --- | --- | --- |
| Native engine | Blood CLI, DriftFS v1 interoperability, bounded file capture, exact range and frame verification | Native tests, `tests/compat.py`, `tests/test_agents.py` |
| Workspace edits | Sparse checkout, atomic manifests, file and directory rename, links and mode changes | [Apply](APPLY.md), `tests/test_apply.py` |
| Coordination | Pinned proposals, per-proposal path grants, merge preview, one conditional publication for a group, resumable history | [Workflow](WORKFLOWS.md), `scripts/agents_demo.py`, `tests/two_clients.py` |
| Agent tools | Read-only by default, optional writes to one operator-selected branch and directory, bounded binary reads and writes | [MCP](MCP.md), `tests/test_mcp.py`, `tests/mcp_s3.py` |
| Read performance | One pinned native process per mount, verified ranges, optional dense prefetch and private cache budgets | [Reader](STREAM.md), [cache](CACHE.md), `scripts/mount_fixture.py` |
| Linux applications | Kernel FUSE, editor saves, file handles, append, Linux rename flags, Git and SQLite | `tests/live_posix.py`, `tests/live_randomized.py` |
| Recovery | Copy-on-write sync checkpoints, validated spool recovery, explicit stale-write handling and candidate IDs on ambiguous publication | [Recovery](RECOVERY.md), `tests/live_recovery.py`, `tests/s3_faults.py`, `tests/full_disk.sh` |
| Backup | Origin verification, both-parent traversal, read-only reachability estimates and fast-forward mirrors | `verify --history`, `audit --inventory`, `mirror` and an independent restore |
| Lab | Pinned source export, matching builds on two disposable Boat guests, loopback fault injection, private disk-backed S3 service | [Test lab](TEST-LAB.md), `scripts/boat-lab.py` |

These checks target trusted writers, immutable snapshots and local Linux tools. They do not establish provider-specific durability, access control for hostile tenants, universal POSIX compatibility or live coherence across machines.

## Next releases

The rows within each stage can proceed independently unless a dependency is stated. Keep readers compatible with v1 fixtures. Any change to the encoded format needs a versioned reader, migration test, dry run and documented downgrade path.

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
| Access | Run credentialed storage behind a trusted broker. Give each worker short-lived grants for its task, allowed paths, byte budget and expiration. Keep merge authority with a separate reviewer. | A revoked or expired session cannot read or write further objects. Cross-task tests cover history, paths, links, logs and cached data. A worker cannot move a protected branch. |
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

### 4. Add optional live collaboration

Keep pinned snapshots reproducible. Design live sessions separately around ordered changes, reconnectable cursors, explicit lease expiry and cache invalidation. Specify the meaning of write, local sync, remote acknowledgement, branch publication and shutdown before exposing the mode. This work depends on authenticated sessions and qualified recovery.

Release only after partition, duplicate-delivery, concurrent rename and reconnect tests show one agreed order with no lost acknowledged write. A pinned reader must remain byte-identical throughout. Include history export and an escape path to a standalone v1 snapshot.

## Per-change review

Use the [lab procedure](TEST-LAB.md) on a trusted commit. Reproduce correctness issues before optimizing. Record commands, environment, raw evidence and an independent restore. Keep destructive experiments and credentials outside agent workspaces. A narrow measurement on one backend should remain labeled with that workload and backend.
