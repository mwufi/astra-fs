# Astra FS test lab on Boat

Use an empty [default sandbox](https://docs.boat.dev/machines) with x86-64 Linux, unprivileged user namespaces and a working [FUSE device](https://www.kernel.org/doc/html/latest/filesystems/fuse/fuse.html). One guest covers the engine, adapters, mounted applications and fault injection. A second guest adds independent clients, cross-machine races and conflict recovery.

Use the separate [Mac media lab](CLOUD-VIDEO.md#reproduce) to generate a 2 GiB movie, publish it with a scoped worker, audit the backup and seek to two exact frames in the original and the viewing copy. It runs on one disposable Boat guest with a Mac as the viewer.

## Test the drive before starting VMs

On macOS or Linux with Git, tar, Bash and Python 3.10+, run this from the repository root for a **trusted commit**. The [drive check](../scripts/check-drive.sh) executes the tests from a temporary Git archive of the specified full commit ID. It ignores uncommitted changes and runs each suite with a fresh environment, private temporary home and loopback storage. It starts no VMs and mounts no volumes.

```sh
pin=$(git rev-parse HEAD)
sh scripts/check-drive.sh "$pin"
```

It checks rename recovery, eject handling, journal restarts, filesystem operations, gateway behavior, two-way folder sync and the lab controller. The local gateway uses the Python store. The Boat lab adds the native Blood executable, real mounts and cross-machine traffic. Reuse the same `"$pin"` for the guest command so later commits do not change the revision under test.

## Check the local working folder

Build or select a trusted native `drift` executable and run the [working-folder check](../scripts/check-working-folder.sh) from the repository root. It uses generated files, private temporary homes and loopback gateways. On macOS it also checks guarded installs, the Swift folder flow and offscreen presentation. Set `DRIFT_TEST_MOTO=1` when boto3 and Moto are available. This runner does not install the app or mount a volume.

```sh
export DRIFT_BIN=/absolute/path/to/drift
DRIFT_TEST_MOTO=1 sh scripts/check-working-folder.sh
```

## Mac playback and drive diagnostics

Run from the root of a checkout containing the diagnostics (`7affd72` or later). These tests use generated data. For playback, use macOS 14+, Python 3.10+, Xcode command-line tools, FFmpeg with libx264 and AAC, and FFprobe. The [startup trace](benchmarks/av-startup-072.md) needs Git commit `ae12dee` locally for the 0.7.2 loader. The other tests exercise the current checkout.

```sh
python3 -IB docs/benchmarks/av-startup-072.py
python3 -IB mac/Tests/test_playback_latency.py --baseline
ASTRA_PAUSED_DELAY_MS=80 python3 -IB mac/Playback/Tests/test_paused_seeks.py
```

For a strict latency check, omit `--baseline`. The test then fails if the first advance takes over two seconds, a freeze exceeds one second or the loader receives over 80% of the movie by five seconds of playback. Baseline mode reports violations and still checks range requests, byte accounting and five seconds of playback.

The last two drive checks need `DRIFT_BIN` set to a trusted native [Mac executable](BLOOD-MAC.md). The last command mounts a temporary NFS volume backed by Moto 5 and boto3. Only pack GETs incur the simulated delay.

```sh
python3 -IB tests/bench_read_contention.py
python3 -IB tests/bench_reuse_frames.py --bin "$DRIFT_BIN"
python3 -IB mac/Drive/bench_media_reads.py --mount --delay-ms 80 --trials 3
```

The first probe checks whether a cold miss blocks a warm read. The second checks [frame reuse across revisions](benchmarks/workspace-reuse.json). The third measures jumps and scans with fresh workspaces. To compare adapters as in the [recorded pairs](RESULTS.md#mac-diagnostics), hold the binary and harness fixed and alternate adapter order.

## Run a trusted commit from the controller

Use Python 3.10+, Git and an authenticated [Boat CLI](https://docs.boat.dev/cli-reference) on the controller. Commit changes first and record the full Git revision you intend to test. The controller sends only the Git archive of the specified revision. The guest receives neither the controller's checkout nor its Boat credentials.

**This command starts two billable VMs.** Each runs with `--no-env --no-snapshots --ttl 3600`. The controller sets a separate 55-minute deadline and tries to stop its own guests on exit. Stopping these VMs erases their disks.

```sh
python3 scripts/boat-lab.py --revision "$(git rev-parse HEAD)" --new 2
```

Add `--extended` to the two-guest command for release qualification. It uses the same two guests and deadlines. It retrieves the executable after checking both digests, runs the native suite under ASan, UBSan and guard mode on one guest, and exercises 10,000 additional random edits. It also records a 512 MiB replacement under a 256 MiB process limit, the [sparse read fixture](../scripts/sparse_fixture.py), and [25 rounds of concurrent proposals](../scripts/exploration_fixture.py).

The [self-host exercise](../scripts/boat-selfhost.sh) uses its own prefix on the private gateway. A publishes a clean Git archive. B compares the mount with its own archive, runs the native tests and rebuilds Astra on the mount. A reviews the binary and checksum in a staging commit, compares them with its independent build and promotes the tested ID. A restored executable must verify its local mirror with an empty credential environment. B reads the released build back by ID. Look for `selfhost.json`, stage logs and a digest-matched `drift-linux-x86_64` in the local result directory. The downloaded copy remains non-executable until packaged.

### Three live mounts

On a Mac controller, add `--live-mounts` to the two-guest command. To replay the [0.7.3 run](benchmarks/boat-three-073.json), use the public tree-equivalent commit `9552b3b97343a14e116919c1630d120e9d27faf1` with `--extended --live-mounts`. The recorded run used a private pre-publication commit with the same Git tree. To replay the [0.7.2 run](benchmarks/boat-three-3c91fcc.json), use `3c91fccc4de5ca954febebf3d761caf1af77cb7f`.

The controller uses an isolated native volume and gives each of the two Linux FUSE clients a separate short-lived token scoped to `Shared`. The first agent writes a request, the second edits the tail of a 16 MiB asset and the Mac responds via a temporary file and rename. The agents then rename the original request and remove the response. The lab requires convergence, a verified final history, constrained range traffic and a sparse patch. The mount uses its own private temporary directory. It leaves the desktop workspace and Finder Favorite alone.

After that exchange the Mac controller uses the same drive backend without a mount. It edits one byte in each of 40 pages and closes the writer before publication. The second instance must open the journal with an empty cache, send exactly 40 bytes of patch data and make zero file reads on the gateway. The first writer’s page reads are counted separately. The Linux guest hashes the entire result and verifies the new history. The controller independently calculates the expected digest from the fixture recipe. See `live_mounts.restart`, `drives-verify.log` and `drives-restart.log` in the lab result.

```sh
pin=$(git rev-parse HEAD)
sh scripts/check-drive.sh "$pin" &&
    python3 -IB scripts/boat-lab.py --revision "$pin" --new 2 --extended --live-mounts
```

The separate [cloud movie test](CLOUD-VIDEO.md#reproduce) uses `--drive` for a direct AVFoundation seek on a regular mounted file, followed by a sparse write and two-way folder sync.

The same run also checks a [Mac working folder](../scripts/boat_working.py). An agent publishes an ordinary file and an original just over the download limit. The Mac edits a local copy, quits and edits offline. A second agent checks the Mac edit and updates the project. A fresh desktop process reopens the saved folder and verifies both changes. The controller checks the final branch head and the deferred original’s path, length and content ID. Use a clean controller checkout at the exact requested revision. The controller compiles the Swift harness from its own checkout.

To rehearse the [working folder benchmarks](benchmarks/working-folder.md) without VMs, run the following in a Mac development environment with a trusted native build, boto3 and Moto. The second command uses a packaged Swift client and synthetic R2 credentials on loopback.

```sh
export DRIFT_BIN="$PWD/drift"
python3 -IB tests/test_boat_working.py
DRIFT_TEST_MOTO=1 python3 -IB mac/Local/test_r2_desktop.py
```

### Concurrent writers without a mount

The [contention test](../tests/drive_contention.py) starts a temporary loopback gateway and issues a different credential to each client. Each round starts from one shared revision. Every writer edits the same file, creates an independent result, and saves both to its own journal. One client closes and reopens its journal before the writers race. A fresh read-only client checks the winning file, every conflict copy, all independent results and the requested file modes. A final read checks the original, pinned contents. The Linux version also verifies every commit with Blood.

```sh
# macOS or Linux, using the Python reference store
python3 -IB tests/drive_contention.py --clients 5 --rounds 5
# Linux, with a built Blood executable
python3 -IB tests/drive_contention.py --bin ./drift --clients 5 --rounds 5
```

The five-writer exercise preserved 20 conflict copies and 25 independent files alongside the current shared file. Native history verification covered 98 commits, including the separate mode changes for new files. The retry count depends on scheduling. The standard check runs a shorter three-writer exercise. These clients use the same filesystem implementation as the drives, with no kernel mount or remote account.

For a longer run, use `--clients 8 --rounds 8`. Each of the eight clients reopens its journal once. On an offline Linux container this queued 128 edits. Every round kept one current version of the shared file and seven conflict siblings. The final snapshot contained 64 independent results, 56 conflict copies and one shared file. Blood verified the 251-commit history and a fresh reader retrieved the original version.

### Package a verified Linux build

On the trusted controller, supply the exact local result directory from a successful extended run. Keep the corresponding Git commit available locally. This step uses no guest, network or credentials. It checks the recorded source archive and executable hashes, both peers and the self-host result, then packages the tested revision with the executable, source, notices, quick start and a SHA-256 manifest. It excludes lab logs and refuses to overwrite an existing package. The lab records are trusted inputs and the checksums are unsigned.

```sh
python3 scripts/package_linux.py test-results/astra-REPLACE-WITH-RUN-ID
python3 scripts/package_linux.py test-results/astra-REPLACE-WITH-RUN-ID --agent
```

The second command builds a portable [agent kit](AGENT-KIT.md) from the same archive. The kit includes a CLI, video publisher, folder sync script, two guides, the license, revision and checksums. Give each worker a separate private token through its secret manager.

Compare the archive with its published digest before extracting into a fresh Linux directory. Follow `QUICKSTART.md` inside the directory. For a reproducible run use the packaged scripts. The default `main` branch can contain later changes. Run `python3 tests/package_linux.py` for offline packaging tests.

### Reuse an existing guest

Use `--new 1` for the single-machine suite. To reuse two existing **disposable** guests instead, run the following. Their owner remains responsible for stopping them. Each guest retains a separate checkout under `/home/user/astra-*` until the guest is discarded.

```sh
python3 scripts/boat-lab.py --revision "$(git rev-parse HEAD)" --guests "$VM_A" "$VM_B"
```

Read `test-results/astra-*/summary.json`, the per-guest logs and benchmark JSON, and both peer logs. A successful two-guest run requires matching executable hashes, complete checkout reports, one winning conditional write and agreement on the original, winning, recovered and integrated commits. An exit 3 in the deliberate race and a full scratch volume are expected. A failed command, missing final report or unexpected test failure needs investigation. Check `boat list` after any interrupted launch. The controller labels its new guests with `astra-run` and the local result directory name.

The two-machine stage starts a disposable, disk-backed [VersityGW v1.12.0](https://github.com/versity/versitygw/releases/tag/v1.12.0) instance on guest A. Its release archive is pinned by SHA-256. Both endpoints bind to loopback and guest B uses private SSH forwards through the controller. Generated credentials live in private memory-backed files on the guests and are removed during cleanup. The server uses a dedicated directory for generated objects, with request, connection, bandwidth and runtime limits. No cloud storage account is needed. Results cover this service and Moto. See the separate real-bucket procedure for provider validation.

## One machine with no cloud storage credentials

With the [Boat CLI](https://docs.boat.dev/cli-reference) installed and authenticated on the controller, create an empty guest. This starts a billable VM. With snapshots disabled, stopping it erases its disk. Save any results before stopping.

```sh
boat new --type default --no-env --no-snapshots --ttl 3600
```

Connect with `boat ssh SANDBOX_ID` using the ID printed by the command. In the guest, use the standard unprivileged account. Check the device before downloading the compiler. If the device is absent, try loading the guest kernel's FUSE module once. A guest that still lacks the device cannot run the mount tests.

```sh
test -c /dev/fuse || sudo modprobe fuse
test -c /dev/fuse && ls -l /dev/fuse
git clone https://github.com/mwufi/astra-fs.git
cd astra-fs
# Select the trusted revision to test, or use the archive controller above.
bash scripts/boat-test.sh --probe
```

After a successful probe, install the system prerequisites in the guest and run the suite. Only package installation requires sudo. Use a trusted revision. For repeatable runs check out the same full commit ID on each machine.

```sh
sudo apt-get update
sudo apt-get install -y build-essential clang curl ca-certificates fuse3 libfuse3-3 git sed util-linux python3-venv
timeout -k 30s 30m bash scripts/boat-test.sh
```

Use Ubuntu 24.04 with Python 3.11 or newer and SQLite support. The disk exhaustion test requires an unprivileged mount namespace and a 2 MiB tmpfs. The script checks the pinned Blood 0.0.25 release archive against a fixed SHA-256, creates a temporary Python environment and runs the following checks. It uses only generated files and a loopback S3 emulator. It does not call Boat, create a real bucket or require a GitHub token.

| Stage | Evidence of success |
| --- | --- |
| Native build and compatibility | Blood tests pass, two codecs read each other's snapshots, one of eight publishers wins and seven stale updates fail |
| Gateway | Scoped HTTP operations, restart and conflict recovery, sparse client, S3 ranges, conditional write preflight and independent offline restore |
| Agent coordination | Competing scoped plans, stale edits, cursor paging, batch publication, cold history checks, audit, mirror and compiled output agree |
| MCP | Real stdio calls on a fixed branch and subtree, binary writes, stale conflicts and an independent Moto-backed checkout |
| Storage failures | A full tmpfs, interrupted uploads, service delays, HTTP 503, lost responses and a write between ETag read and publication leave acknowledged data readable |
| CLI with Moto | The SDK handles a fork, conditional writes, a cross-frame read and verification |
| Overlay with Moto | A simulated FUSE event loop edits, syncs, renames and seals via the S3 bridge |
| Kernel FUSE with Moto and with a directory | Both real mounts read and rewrite a header, compile and execute on the mount, then unmount and verify from a cold reader |
| Filesystem recovery | A killed writer restores its last synced namespace. Git, SQLite, Linux rename flags and seeded random edits agree after cold checkout |
| Local build fixture | Each client restores the same 2,049 files with cold and warm caches, compares all files and builds and runs the program |

The fixture timings measure local checkout. Record actual mounted build times separately. A probe alone does not establish that mounting is permitted. Treat a denied mount as a failed run. Keep the stdout and stderr, Git SHA and JSON under `test-results/`. From the controller, use [Boat file transfer](https://docs.boat.dev/ssh-access) to collect the files. Run `boat stop SANDBOX_ID` when done. The one-hour auto-stop is a backstop. An external controller should also stop the guest on timeout or failure.

## Measure the mount separately

Use the built executable in a guest with GCC, FUSE 3 and a Python environment containing mfusepy. The first command uses a local directory. The second writes generated data to two fresh children of a trusted scratch prefix and needs the S3 SDK. Objects remain in that prefix for the operator's retention policy.

```sh
python3 scripts/mount_fixture.py ./drift --headers 2048 --trials 3 > local-mounted.json
python3 scripts/mount_fixture.py ./drift --headers 48 --trials 3 \
    --s3-scratch s3://YOUR-TEST-BUCKET/astra-ci > gateway-mounted.json
```

The fixture rotates reader order across trials. Every trial starts a fresh mount without an application disk cache. Dense trials compile the program, execute it and compare the entire input tree. Sparse trials compare 192 sampled bytes in a 3 MiB file. Each report records time to mount, time to first file, end-to-end time, native reader count, logical GETs and bytes. Compare modes within one workload and backend. The header counts differ to bound the cost of the legacy process-per-read control.

## A real bucket and two clients

For real provider behavior, use an **isolated, trusted test bucket**, a unique run prefix and short-lived credentials limited to that scope. Use read/write access and the minimum listing permission for missing keys to return 404. No production credentials, customer data or public runner access. Keep untrusted pull requests away from the credentialed job. A compatible service must implement exact ranges, ETags and [conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html). Set the correct AWS region and use AWS_ENDPOINT_URL_S3 only for a trusted alternative endpoint.

On a prepared VM, after building ./drift, create a fresh environment for the real mount. The test below **writes real objects**, leaves them under a new random child of the specified prefix, and compiles and runs a generated C program. Use only a bucket whose writers you trust. The first-stage script never runs this command.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install 'mfusepy>=3.2,<4' 'boto3>=1.36,<2'
timeout -k 20s 5m python3 tests/live_mount.py ./drift --s3-scratch s3://YOUR-TEST-BUCKET/astra-ci
```

The test prints the exact store URI it used. On two separate VMs, use the same build, activated Python environment and that store URI. Give each its own fresh cache. Use one run prefix for each trial.

```sh
export DRIFT_S3_BRIDGE="$PWD/store/s3_bridge.py"
export DRIFT_STORE="s3://YOUR-TEST-BUCKET/astra-ci/run-REPLACE-WITH-PRINTED-ID"
export DRIFT_CACHE="$(mktemp -d)"
./drift verify main
./drift head main
```

Run the two commands below concurrently, one per VM, with the exact same fresh store URI. Give each trial a new run prefix. The test writes coordination keys to `_test/` with create-only semantics and waits up to 90 seconds for a peer at each barrier.

```sh
# Guest A
python3 tests/two_clients.py ./drift --role a --store "$DRIFT_STORE" --workflows
# Guest B
python3 tests/two_clients.py ./drift --role b --store "$DRIFT_STORE" --workflows
```

1. Both guests verify the same base, bytes and executable. A read-only mount on A stays pinned as B advances the branch. A fresh resolution sees B’s new head.
2. Both guests race a replacement from a common base. Exactly one succeeds. The loser exits 3. Both read the winning bytes and reverify the original ID.
3. A checkpoints a writable mount. B advances its branch before A unmounts. A rescues the conflicting [local spool](RECOVERY.md) to a new branch. Both verify the two outcomes and their parentage.
4. Each guest publishes an independent directory, file and symlink. A reviews exact pins and integrates both on a review branch with path grants. Both peers test sparse exports at the staged ID before A promotes that exact candidate and checks stale retry rejection. Both page through the resulting history, check a fresh checkout and agree on the head. A audits the store and verifies an independent local mirror.
5. Run fault injection against the isolated loopback service only. The full guest suite exercises the SDK and storage failures without touching an external bucket. Acknowledged local syncs require the complete spool to survive.

Apply a retention policy only to disposable test prefixes. The test client never deletes remote objects. Use a separate cleanup identity if needed.

## Bounded autonomous iteration

The controller runs a pinned revision and retains logs locally. Publishing a branch or opening a PR is a separate review decision. Keep Boat control credentials and repository write access on the controller, outside the VMs. Prefer a [restricted, expiring Boat key](https://docs.boat.dev/cli-reference) and a separate short-lived role for real storage. If using GitHub Actions, restrict [AWS OIDC](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) to a trusted ref or protected environment. Avoid a persistent self-hosted runner exposed to [public pull requests](https://docs.github.com/en/actions/reference/security/secure-use).

For a first automated experiment, cap runs at two VMs and an hour per guest. Enforce an independent controller deadline and a limit on launches, storage, requests and egress. Compare a baseline and one change on the same guest, alternating order. Record host CPU, kernel, compiler, code SHA, cache state, request counts, bytes, time to first file and full build time. Measure repeated trials and inspect outliers. Shared CPU scheduling is noisy.

Stop on any incorrect byte, lost acknowledged write, unexpected conflict outcome, runaway resource use or inconclusive result. Keep experimental changes on a review branch until approved. Measure the persistent range reader against the legacy control and opt-in whole-pack reads. Keep sparse byte cost visible alongside compiler wall time.
