# Astra FS

**Branchable workspaces for coding agents, written in [Blood](https://blood-lang.org).** A branch starts as a 64-byte pointer. Two agents can share the same code and assets, modify separate paths, then merge without copying the full project. Keep objects in a local directory or an S3 prefix.

Astra FS 0.2.0 uses the `drift` CLI and DriftFS v1 storage format. The native client can read and write snapshots shared with the original Python implementation, subject to the UTF-8 and file type limits below. This is an independent MIT-licensed experiment. SpaceFS has its own protocol and storage format.

[Boat test lab](docs/TEST-LAB.md) · [Storage format](docs/FORMAT.md) · [Benchmark data](docs/benchmark.json) · [Interactive research report](docs/DriftFS-Blood-Research.html) (open the HTML file locally)

## Build and run

The tested configuration is x86-64 Linux with glibc, [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25) and Clang 19. Check the compiler archive against its release checksums. The project pins the toolchain in `package.blood`.

```sh
git clone https://github.com/mwufi/astra-fs.git
cd astra-fs
blood --version
blood check
blood test --release --engine native
BLOOD_CPU=generic blood build --release -o drift
./drift --help
sh scripts/demo.sh
```

The demo forks a tiny C project, edits one header and checks that the original branch still says 41. If a C compiler is available, it builds the proposed branch and checks for 42. It then merges, verifies both revisions and removes the temporary workspace. This local workflow runs without Python, a FUSE device or cloud credentials.

Blood is [early pre-alpha](https://blood-lang.org/changelog) and its cryptographic code is unaudited. Keep independent backups and use disposable test data.

## Where the implementation lives

| Source | Responsibility |
| --- | --- |
| main.blood, objects.blood | CLI, verified disk cache, lookup and logical I/O counters |
| chunk/ | Normalized Gear chunking and stable boundary tests |
| format/ | Canonical JSON, compressed pages, locators and overlay validation |
| write.blood | File capture, deduplication, packing, snapshots, one-file changes, sealing |
| read.blood, perm.blood | Verified sparse reads, checkout by pack, Linux file modes |
| history.blood | Diff and three-way merge through both parents |
| store/*.blood | Local object operations, durable ref replacement, process transport |
| engine_tests.blood | End-to-end native test with a fork, a stale edit and a restore |
| store/s3_bridge.py | Optional S3 SDK worker with one connection pool per command |
| bridges/mount.py | Optional FUSE adapter and local writable overlay |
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
first=$("$d" merge "$code" --base "$base")
second=$("$d" merge "$art" --base "$first")
"$d" verify "$second"
"$d" --stats checkout main "$work/build"
"$d" --stats checkout main "$work/build-again"
"$d" cat "$second" assets/sky --offset 0 --length 4
printf '\nWorkspace retained in %s\n' "$work"
```

- A revision can be a branch or a full commit ID. Use the exact ID to reproduce a build. Writes default to main.
- **A full push captures every file, including hidden files, credentials and .git.** Use a clean export and stop concurrent changes. It memory-maps regular files. Truncating one during a push can terminate the process. Keep the store, cache and checkout in separate trusted directories.
- To update a full checkout, pass its original commit ID to `push DIR --base ID`. Never push a partial checkout as a complete tree. Omitted paths become deletions. Use `replace PATH FILE --base ID` for an existing regular file. It preserves that path's mode.
- `checkout REV NEWDIR --only engine --only assets/sky` extracts selected paths. The target must be absent. `prefetch REV --metadata` warms the index. Omit the flag to fetch full packs. The optional private disk cache has no size limit or automated eviction.
- `merge` combines disjoint file changes and equal edits. It rejects divergent changes to a path, unrelated histories and ambiguous merge bases. It does no line merging. `revert REV --base ID` appends a commit restoring a previous tree.
- Exit status 3 means conflict. Re-read the head and review competing changes. A failed final update can leave a valid unpublished commit. If you receive a candidate ID after a lost response, inspect `head BRANCH` and `log BRANCH` before retrying.
- `--stats` emits JSON on stderr. Counts represent successful logical object operations. They exclude failed lookups, SDK retries, transport details and the S3 adapter's conditional-write validator read.

## Storage design

A branch resolves to an immutable commit. Its sorted index maps the first path of each compressed metadata page to that page's digest. Each file records chunks with a pack digest, offset and length. A pack targets 4 MiB, so 1,024 distinct 4 KiB files can share one object. A larger chunk occupies a pack on its own. Deduplication uses content-defined boundaries with a 256 KiB minimum, 2 MiB normalization point and 16 MiB maximum. The last chunk can be short.

A small read within a large chunk can fetch and verify only the covering 128 KiB frames. Full checkout groups writes by pack and visits each referenced pack once. A fork needs no data copy. Publication writes packs, changed pages and a commit before conditionally replacing the branch head. See [the format and failure modes](docs/FORMAT.md) for exact keys and encodings.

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

The worker reuses a single boto3 client over pipes and handles requests serially. The service must support consistent reads, exact byte ranges, ETags, conditional PUT using If-Match and If-None-Match, and meaningful missing-key responses. Verify these on a disposable prefix. Keep credentials outside jobs running untrusted code. Branches share storage and are not access boundaries. Avoid lifecycle expiry on reachable objects.

## Optional Linux mount

Install FUSE 3 and make /dev/fuse available to the mounting user. In the Python environment above, install `python3 -m pip install 'mfusepy>=3.2,<4'`. The following uses the local store from the two-agent example. The mount runs in the foreground.

```sh
export DRIFT_STORE="$work/objects"
mkdir "$work/mnt"
"$d" fork main session
python3 bridges/mount.py --bin "$d" --store "$DRIFT_STORE" mount session "$work/mnt" --spool "$work/pending"
```

Omit --spool to mount read-only. Use a new, private spool outside the mount. From another shell, close all open files, leave the mount and run `fusermount3 -u /absolute/path/to/mnt` using the actual mount path. Wait for the first process to exit successfully. A mount pins one commit. The adapter loads all metadata, caches up to 512 frames, invokes the Blood CLI on misses and copies a file into the spool on its first non-truncating edit.

**Remote publication occurs on clean unmount.** Local fsync covers the spool file. Changes to names and open handles remain in RAM. A crash can lose edits. If publication fails after writing pending.json, retain the spool. To rescue a conflict in the local example, use the original base from the manifest and a new branch.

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

The checks cover both writer-reader directions, concurrent publishers, merges, malicious paths and locators, corrupted cache and origin bytes, verified ranges, partial checkouts and the mount overlay. The default bridge tests substitute the kernel event loop. For the opt-in real mount test run `DRIFT_TEST_FUSE=1 sh scripts/check.sh` on a suitable host. To exercise S3 entirely on loopback, install `python3 -m pip install 'moto[server]>=5.2,<6' 'boto3>=1.36,<2'` inside the virtual environment and run `DRIFT_TEST_MOTO=1 sh scripts/check.sh`.

For a full Linux test, combine the two switches with `DRIFT_TEST_MOTO=1 DRIFT_TEST_FUSE=1 sh scripts/check.sh`. This also runs a real FUSE mount against loopback S3. See the [test lab guide](docs/TEST-LAB.md) for a disposable Boat VM, an optional real-bucket test and two-client race checks.

The [recorded run](docs/benchmark.json) used a local backend and GCC. Six trials alternate the order of the clients. Each of the 24 checkouts launches a new process, restores 2,049 files, verifies every file and compiles and runs a program. The empty-cache and warm-cache measurements use different output directories. The OS cache is left alone. The original Python test with a simulated delay appears separately in the report. No live AWS, kernel mount or direct SpaceFS performance measurement is claimed.

## Limits and licensing

The format supports UTF-8 paths, regular files, directories, low nine permission bits, nanosecond mtime and restricted relative symlinks. Absolute links and targets containing a parent component are rejected. Hard-link identity, sparse extents, ACLs, xattrs, ownership and special files are unsupported. Full tree operations require metadata to fit in memory. A single file manifest must fit in a 64 MiB metadata page. Command-level I/O is serial. Mounts have no live cross-client coherence.

The store assumes trusted writers. SHA-256 identifies bytes and detects accidental corruption. It does not authenticate branches or prevent rollback. Names and contents are plaintext. There is no garbage collector. Old, failed and abandoned writes consume space. Use a disposable store and keep your own backups.

The project is distributed under [MIT](LICENSE). The Blood runtime notices are in [legal/](legal/). No compiler or third-party Python packages are bundled.
