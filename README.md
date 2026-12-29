# Astra FS

**Branchable workspaces for agents, written in [Blood](https://blood-lang.org).** A branch starts as a 64-byte pointer. Two agents can share the same code and assets, modify separate paths, then merge without copying the full project. Keep objects in a local directory or an S3 prefix.

**Pick a workflow** · [Coding, large worlds and shared video](docs/ARCHITECTURE.md#fit-by-workload). See how [file saves, cross-machine publication and optional history](docs/ARCHITECTURE.md) differ, with [matched Astra and LSVD results](scripts/lsvd_lab/flush/README.md).

**Try the workflows** · [Sparse Git worktree and scoped merge](examples/agent-worktree/README.md) · [Linked Blender scene with Git LFS](examples/worldbuild/README.md) · [Read a range of a pinned LFS object](examples/lfs-range/README.md) · [R2 grants for Git LFS](docs/LFS-R2.md).

**Private R2** · [Set up a Finder drive, verify a folder and grant a worker access](docs/PRIVATE-R2.md). A Mac and a trusted cloud agent can talk to the same private bucket directly. The [latest six-pair trial](docs/benchmarks/r2-mac-paired.json) decoded a frame near the end of a 2.15 GB movie in a median 0.563 seconds after opening the workspace. Each run consumed 2.33 MB of R2 response bodies, including metadata.

![Cloud agents and Finder exchange edits through a private gateway. The Mac can request only the ranges needed for playback.](docs/drive-flow.svg)

- **On a Mac**, [install the app](docs/MAC.md). Select a project and choose [**Work locally…**](docs/FINDER.md#keep-an-offline-working-copy) for ordinary Finder files with background sync. [Compare local operations and sync times](docs/benchmarks/working-folder.md). Open the [on-demand drive](docs/FINDER.md#connect-and-pin-the-on-demand-drive) to read remote originals by range. See [Mac performance measurements](docs/benchmarks/working-folder.md).
- **On an agent**, [clone metadata and fetch selected inputs](docs/CLOUD-CLI.md), [sync a directory](docs/SYNC.md) or [mount the branch on Linux](docs/LIVE-MOUNT.md). The [three-client exercise](docs/RESULTS.md#build-11-with-writable-finder-and-cloud-agents) covered saves, renames and deletions on two Linux workers and a Mac.
- **For a large render**, [publish the original and a compact viewing copy](docs/VIDEO-PUBLISH.md). In a [Boat trial](docs/CLOUD-VIDEO.md#build-11-handoff), the Mac opened a regular mounted MP4 and decoded a frame near the end of a 2.15 GB movie after reading 2.56 MB. A separate [Quick Look test](docs/PLAYBACK.md#regular-files-in-macos) read under 0.5 MB for a thumbnail of a 91 MB movie. Applications choose how much to read.

Clone `main` for current development. The [verification record](docs/RESULTS.md) identifies the exact revision for each tested build. Start with the app’s **Open local workspace** to try a 24-second sample. For direct storage, use the **Cloudflare R2** tab in the full build. For centrally enforced branch and path write grants, [operate a gateway](docs/GATEWAY-OPS.md). Your provider sets capacity and prices. This build targets trusted teams and requires [independent backups](docs/BACKUPS.md). The lab VMs are temporary. Check the [desktop limitations](docs/RESULTS.md#desktop-and-production-limits) before mounting a live branch.

Astra FS 0.7.2 uses the `drift` CLI and DriftFS v1 storage format. The native client can read and write snapshots shared with the original Python implementation, subject to the UTF-8 and file type limits below. This is an independent MIT-licensed experiment. SpaceFS has its own protocol and storage format.

[Research](docs/RESEARCH.md) · [Run a sparse task](docs/TASKS.md) · [Agent workflow](docs/WORKFLOWS.md) · [Combined review](docs/REVIEW.md) · [Blender and large assets](docs/ASSETS.md) · [Atomic edits](docs/APPLY.md) · [MCP tools](docs/MCP.md) · [Mount recovery](docs/RECOVERY.md) · [Boat lab](docs/TEST-LAB.md) · [Verified results](docs/RESULTS.md) · [Roadmap](docs/ROADMAP.md)

| When you want to… | Start here |
| --- | --- |
| Save a project or package tree | [Copy and verify a folder](docs/NODE-MODULES.md) and restore it to a fresh path before retiring the original. |
| Set a task’s working set and read budget | [Preview a cold checkout](docs/CHECKOUT-PLAN.md), select exact files and compare predicted and actual GETs. |
| Check for changed task inputs | [Record file, missing-name and listing dependencies](docs/READ-SETS.md), then compare them with the combined candidate. |
| Give several agents a common base | Pin `head main`, then `fork ID NAME` per agent. Each branch has its own conditional updates. |
| Change several files in one operation | Use [`apply`](docs/APPLY.md) with a versioned manifest or the [stdio MCP server](docs/MCP.md) with a branch and optional subtree. |
| Approve the proposed changes | Stage exact IDs with path grants using `integrate`, [test the combined tree](docs/REVIEW.md), then run `promote ID --base ID`. |
| Edit a shared folder | Open the [Mac drive](docs/FINDER.md) on the same branch as a [Linux drive](docs/LIVE-MOUNT.md) or a [sync client](docs/SYNC.md). |
| Work in a shell, editor or compiler | Use a [pinned Linux mount](docs/STREAM.md) or `checkout REV DIR --only PATH`. |
| Open an asset in Blender | Discover linked inputs on a pinned mount, then [export the selected files and test offline](docs/ASSETS.md). |
| Catch up after being offline | Page through `changes REV --since ID` and inspect the net changes. |
| Validate and preserve the result | Use `verify REV --history`, `mirror REV DEST` and `audit --inventory`. |

## Publish a video from an agent

Give the worker the [portable agent kit](docs/AGENT-KIT.md). On the worker, supply `ASTRA_URL`, `ASTRA_TOKEN_FILE` and `ASTRA_BRANCH` for an existing [scoped branch](docs/GATEWAY-AUTH.md). Use Python 3.10+ and FFmpeg with libx264 for the optional viewing copy. Capture the base before the render starts.

```sh
set -eu
base=$(python3 scripts/astra.py head)
python3 scripts/astra.py clone job --ref "$base"
# Render and close render.mp4 here. The clone contains only metadata.
tip=$(python3 scripts/astra_video.py render.mp4 videos/shot.mp4 --base-from job)
python3 scripts/astra.py link videos/shot.mp4 --ref "$tip" --at 12.50
```

Open the resulting link in Astra FS with **⌘L**. The Mac must have its own access to that workspace. Choose **Preview** or **Original** to inspect the same moment. See [how the player reads ranges](docs/research/MAC-STREAMING.md), [the cloud trial](docs/CLOUD-VIDEO.md) and [Linux verification](docs/RESULTS.md). For a single unmodified upload use `astra.py push` in place of `astra_video.py`. The `drift` commands below are the native client for trusted hosts with direct storage access.

## Build and run

For Apple Silicon, use the [Mac build and checks](docs/BLOOD-MAC.md). The tested Linux configuration is x86-64 with glibc, [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25) and Ubuntu Clang 18.1.3. Check the compiler archive against its release checksums. The project pins the toolchain in `package.blood`.

```sh
# From the root of the 0.7.2 source checkout
blood --version
blood check
blood test --release --engine native
BLOOD_CPU=generic blood build --release -o drift
./drift --help
sh scripts/demo.sh
```

The demo forks a tiny C project, edits one header and checks that the original branch still says 41. If a C compiler is available, it builds the proposed branch and checks for 42. It then merges, verifies both revisions and removes the temporary workspace. This local workflow runs without Python, a FUSE device or cloud credentials.

With Python and a C compiler, run `python3 scripts/agents_demo.py ./drift --agents 8` for a complete local coordination exercise. It forks sparse workspaces, publishes independent batches, compares concurrent merges with a single group publication, restores the accepted tree and runs the compiled program. Try 64 workspaces to exercise contention.

The [sparse task example](docs/TASKS.md) combines a checkout budget, declared inputs, a stale proposal, compilation and an offline restore. The [0.6 Linux package](docs/TEST-LAB.md#package-a-verified-linux-build) includes those tools, the multi-frame Blender example and the exact sources that ran on Boat.

Blood is [early pre-alpha](https://blood-lang.org/changelog) and its cryptographic code is unaudited. Keep independent backups and use disposable test data.

## Where the implementation lives

| Source | Responsibility |
| --- | --- |
| main.blood, objects.blood, cache.blood | CLI, verified disk cache, lookup, admission limits and logical I/O counters |
| chunk/ | Normalized Gear chunking and stable boundary tests |
| format/ | Canonical JSON, compressed pages, locators and overlay validation |
| write.blood | File capture, deduplication, packing, snapshots, one-file changes, sealing |
| read.blood, stream.blood, perm.blood | Verified sparse reads, persistent pipe reader, checkout by pack, Linux file modes |
| apply.blood, history.blood | Ordered operations, path review, three-way merges and atomic integration |
| changes.blood, inspect.blood | First-parent change cursors and machine-readable metadata |
| audit.blood, mirror.blood | Reachability, full-history validation, exact promotion and verified copies |
| store/*.blood | Local object operations, durable ref replacement, process transport |
| engine_tests.blood | End-to-end native test with a fork, a stale edit and a restore |
| store/s3_bridge.py | Optional S3 SDK worker and conditional branch updates |
| bridges/cloud/, scripts/astra_gateway.py | Authenticated HTTP ranges, durable upload receipts and native publication |
| scripts/astra.py, scripts/astra_video.py | Remote agent operations, pinned viewer links and optional video encoding |
| mac/ | Native Swift desktop, writable Finder drive, range loader and installer |
| deploy/gateway/, scripts/astra_backup.py | Private TLS gateway deployment, backup, verification and restore |
| bridges/mount.py | Optional FUSE adapter, pinned Blood reader and local writable overlay |
| bridges/agent_mcp.py | Optional stdio MCP adapter with a fixed branch and optional subtree |
| reference/driftfs/ | Python v1 compatibility oracle, SDK adapter and FUSE operations |

The local CLI and engine compile from Blood. Blood's libc binding supplies fchmod. No original C chunker or Python runtime is needed for local use. The optional Python adapters use the reference store and overlay modules. The Python CLI is bundled to measure and verify both implementations against the same bytes.

## A workspace for two agents

Run the following from the repository root after building. Use a fresh directory for the example. The command substitution for the base captures the exact commit that both agents see.

```sh
d="$PWD/drift"
work=$(mktemp -d)
export DRIFT_STORE="$work/objects" DRIFT_CACHE="$work/cache"
mkdir -p "$work/src/engine" "$work/src/assets"
printf 'v1\n' > "$work/src/engine/version"
printf 'sunrise\n' > "$work/src/assets/sky"
base=$("$d" --stats push "$work/src" -m "baseline")
"$d" fork "$base" renderer
"$d" fork "$base" art

printf 'v2\n' > "$work/code-edit"
printf 'dusk\n' > "$work/art-edit"
code=$("$d" replace engine/version "$work/code-edit" -b renderer --base "$base")
art=$("$d" replace assets/sky "$work/art-edit" -b art --base "$base")
"$d" diff "$base" "$code"
"$d" diff "$base" "$art"
"$d" fork "$base" review
first=$("$d" merge "$code" -b review --base "$base" --allow-path engine)
second=$("$d" merge "$art" -b review --base "$first" --allow-path assets)
"$d" verify "$second" --history
test "$("$d" cat "$second" engine/version)" = v2
test "$("$d" cat "$second" assets/sky)" = dusk
"$d" promote "$second" --base "$base"
"$d" --stats checkout main "$work/build"
"$d" --stats checkout main "$work/build-again"
"$d" cat "$second" assets/sky --offset 0 --length 4
printf '\nWorkspace retained in %s\n' "$work"
```

- A revision can be a branch or a full commit ID. Use the exact ID to reproduce a build. Writes default to main.
- **A full push captures every file, including hidden files, credentials and .git.** Use a clean export and stop concurrent changes. Capture uses bounded reads of up to 32 MiB and checks each open file for changes during the read. There is no atomic snapshot of a changing source directory. Keep the store, cache and checkout in separate trusted directories.
- To update a full checkout, pass its original commit ID to `push DIR --base ID`. Never push a partial checkout as a complete tree. Omitted paths become deletions. Use `replace PATH FILE --base ID` for an existing regular file. It preserves that path's mode. For a sparse workspace, [apply only the edited paths](docs/APPLY.md).
- `checkout REV NEWDIR --only engine --only assets/sky` extracts selected paths. The target must be absent. `prefetch REV --metadata` warms the index. Use `prefetch REV --only engine` to warm the packs covering those paths. The [disk cache](docs/CACHE.md) accepts an optional `DRIFT_CACHE_BYTES` budget. Inspect it with `cache` and trim with `cache --limit BYTES`.
- `promote ID --base ID` requires an existing branch still at its expected head and a full candidate ID descended along first parents. Review and test the exact ID before promotion. Each newly traversed snapshot is verified at the origin up to the old base. Use `verify ID --history` to check older data too.
- `merge` combines disjoint file changes and equal edits. It rejects divergent changes to a path, unrelated histories and ambiguous merge bases. Use `--dry-run` for JSON conflict details and repeat `--allow-path` to restrict the incoming changes. Merge works at path granularity. `revert REV --base ID` appends a commit restoring a previous tree.
- Exit status 3 means conflict. Re-read the head and review competing changes. A failed final update can leave a valid unpublished commit. If you receive a candidate ID after a lost response, inspect `head BRANCH` and `log BRANCH` before retrying.
- `--stats` emits JSON on stderr. Counts represent successful logical object operations. They exclude failed lookups, SDK retries, transport details and the S3 adapter's conditional-write validator read.

## Storage design

A branch resolves to an immutable commit. Its sorted index maps the first path of each compressed metadata page to that page's digest. Each file records chunks with a pack digest, offset and length. A pack targets 4 MiB, so 1,024 distinct 4 KiB files can share one object. A larger chunk occupies a pack on its own. Deduplication uses content-defined boundaries with a 256 KiB minimum, 2 MiB normalization point and 16 MiB maximum. The last chunk can be short.

A small read within a large chunk can fetch and verify only the covering 128 KiB frames. Full checkout groups writes by pack and visits each referenced pack once. Sparse checkout uses the page directory to skip unrelated metadata, coalesces adjacent ranges and counts repeated locators once when choosing a full pack. A fork needs no data copy. Publication writes packs, changed pages and a commit before conditionally replacing the branch head. See [the format and failure modes](docs/FORMAT.md) for exact keys and encodings.

## Optional S3 access

Use a private virtual environment with Python 3.10 or later. Run inside the project root so the worker can find the reference SDK adapter. The SDK reads the usual AWS credentials and region. For a compatible service, set AWS_ENDPOINT_URL_S3. Use only a trusted endpoint and an existing test bucket with a fresh prefix.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install 'boto3>=1.36,<2'
export DRIFT_S3_BRIDGE="$PWD/store/s3_bridge.py"
export DRIFT_STORE="s3://YOUR-BUCKET/driftfs/test-prefix"
# Use a clean export for a first push. This writes real objects and keeps history.
"$d" push "$work/src"
"$d" verify main
```

The worker handles requests serially over pipes with a reusable boto3 client for reads and immutable uploads. Conditional branch writes use a separate client with automatic retries disabled. A lost response can hide a successful update. Inspect the branch before retrying. Set `DRIFT_S3_TIMEOUT` to change the SDK read timeout in seconds, from 1 to 300 with a default of 30. The service must support consistent reads, exact byte ranges, ETags, conditional PUT using If-Match and If-None-Match, and meaningful missing-key responses. Verify these on a disposable prefix. Keep credentials outside jobs running untrusted code. Branches share storage and are not access boundaries. Avoid lifecycle expiry on reachable objects.

## Optional Linux mount

Install FUSE 3 and make /dev/fuse available to the mounting user. In the Python environment above, install `python3 -m pip install 'mfusepy>=3.2,<4'`. The following uses the local store from the two-agent example. The mount runs in the foreground.

```sh
export DRIFT_STORE="$work/objects"
mkdir "$work/mnt"
"$d" fork main session
python3 bridges/mount.py --bin "$d" --store "$DRIFT_STORE" mount session "$work/mnt" --spool "$work/pending"
```

Omit `--spool` to mount read-only. Choose a new, private spool outside the mount, store and cache. After closing files and leaving the mount, run `fusermount3 -u /absolute/path/to/mnt` in another shell. Wait for the foreground process to exit successfully.

A mount pins one commit, loads its metadata, keeps up to 512 verified frames and shares one [persistent native reader](docs/STREAM.md) across file accesses. Default range reads keep sparse access economical. Add `--prefetch-packs` for dense compiler workloads. Use `--stats` to see the reader’s logical object requests and bytes.

**Remote publication occurs on clean unmount.** Successful file and directory syncs checkpoint the current namespace and local data to the private spool. Later edits use copy-on-write. Unsynced changes can be lost on a crash. Preserve the entire spool, including `pending.json` and `checks-v1/`. Read the [recovery procedure](docs/RECOVERY.md) before retrying an ambiguous update. To rescue a confirmed conflict, choose an unused branch at the original base.

```sh
base=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base"])' "$work/pending/pending.json")
"$d" fork "$base" rescue
python3 bridges/mount.py --bin "$d" --store "$DRIFT_STORE" recover "$work/pending" rescue
"$d" verify rescue
```

## Reproduce the checks

The compatibility and integration tests use Python 3.10 or newer. The fixture benchmark also needs GCC or a C compiler selected with CC. Set DRIFT_BIN to override the default executable at ./drift.

```sh
export DRIFT_BIN="$PWD/drift"
sh scripts/check.sh
python3 scripts/build_fixture.py "$DRIFT_BIN" > my-run.json
```

To rerun just the packaging, dependency and budget checks from that suite, use these commands.

```sh
python3 tests/package_linux.py
python3 tests/read_set.py ./drift
python3 tests/checkout_plan.py ./drift
```

The [asset guide](docs/ASSETS.md#reproduce-the-measurements) describes the optional Blender tests. The default suite exercises native and Python compatibility, multi-agent integration, merge conflicts, corruption, cache limits, recovery, sparse reads and a simulated FUSE loop. The optional suites exercise real devices and SDKs.

| Flag | Extra prerequisites |
| --- | --- |
| `DRIFT_TEST_FUSE=1` | Linux FUSE 3, `/dev/fuse`, fusermount3, mfusepy, Git, sed and Python SQLite support |
| `DRIFT_TEST_MOTO=1` | boto3 and moto[server] for S3 and HTTP fault tests |
| `DRIFT_TEST_DISK=1` | Unprivileged user and mount namespaces for a disposable 2 MiB tmpfs |
| `DRIFT_TEST_VIDEO=1` | FFmpeg with libx264, AAC and fd protocol plus FFprobe |
| `DRIFT_TEST_MCP=1` | Python 3.11+ and `bridges/requirements-mcp.txt` |

The [two-machine Boat lab](docs/TEST-LAB.md) enables FUSE, Moto, disk and MCP tests. It races clients over private forwards against a disk-backed S3 service. Add `DRIFT_TEST_VIDEO=1` to a local Linux run with FFmpeg to exercise the publisher. Use the separate [cloud media lab](docs/CLOUD-VIDEO.md#reproduce) to check decoded frames and playback from macOS.

[Storage format](docs/FORMAT.md) · [Original checkout benchmark](docs/benchmark.json) · [Historical research report](docs/DriftFS-Blood-Research.html). The historical files predate 0.3.0. Use `scripts/build_fixture.py` to restore, compare, compile and run 2,049 files across 24 checkouts or `scripts/mount_fixture.py` to measure real mounted dense and sparse reads.

## Limits and licensing

The format supports UTF-8 paths, regular files, directories, low nine permission bits, nanosecond mtime and restricted relative symlinks. Absolute links and targets containing a parent component are rejected. Hard-link identity, sparse extents, ACLs, xattrs, ownership and special files are unsupported. Full tree operations require metadata to fit in memory. A single file manifest must fit in a 64 MiB metadata page. Command-level I/O is serial. Mounts pin their starting revision. Metadata calls on an unlinked open handle can return `ESTALE` even when data I/O still works.

The store assumes trusted writers. Scope flags constrain the operations available through a particular tool. Keep the underlying store and credentials inaccessible to untrusted agents. SHA-256 identifies bytes and detects accidental corruption. It does not authenticate branches or prevent rollback. Names and contents are plaintext. There is no garbage collector. Old, failed and abandoned writes consume space. Use a disposable store and keep your own backups.

The project is distributed under [MIT](LICENSE). The Blood runtime notices are in [legal/](legal/). No compiler or third-party Python packages are bundled.
