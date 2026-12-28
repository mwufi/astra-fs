# Astra FS test lab on Boat

Start with one disposable [default sandbox](https://docs.boat.dev/machines) on Boat. Its 4 shared vCPUs, 8 GB RAM, 51 GB disk and x86-64 Ubuntu guest should be enough for the included workload. A usable [FUSE device](https://www.kernel.org/doc/html/latest/filesystems/fuse/fuse.html) is the first thing to check. A dedicated benchmarking server is unnecessary for the first correctness run.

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
bash scripts/boat-test.sh --probe
```

After a successful probe, install the system prerequisites in the guest and run the suite. Only package installation requires sudo. Use a trusted revision. For repeatable runs check out the same full commit ID on each machine.

```sh
sudo apt-get update
sudo apt-get install -y build-essential clang curl ca-certificates fuse3 libfuse3-3 python3-venv
timeout -k 30s 30m bash scripts/boat-test.sh
```

The script checks the pinned Blood 0.0.25 release archive against a fixed SHA-256, creates a temporary Python environment and runs the following checks. It uses only generated files and a loopback S3 emulator. It does not call Boat, create a real bucket or require a GitHub token.

| Stage | Evidence of success |
| --- | --- |
| Native build and compatibility | Blood tests pass, two codecs read each other's snapshots, one of eight publishers wins and seven stale updates fail |
| CLI with Moto | The SDK handles a fork, conditional writes, a cross-frame read and verification |
| Overlay with Moto | A simulated FUSE event loop edits, syncs, renames and seals via the S3 bridge |
| Kernel FUSE with Moto and with a directory | Both real mounts read and rewrite a header, compile and execute on the mount, then unmount and verify from a cold reader |
| Local build fixture | Each client restores the same 2,049 files with cold and warm caches, compares all files and builds and runs the program |

The fixture timings measure local checkout. Record actual mounted build times separately. A probe alone does not establish that mounting is permitted. Treat a denied mount as a failed run. Keep the stdout and stderr, Git SHA and JSON under `test-results/`. From the controller, use [Boat file transfer](https://docs.boat.dev/ssh-access) to collect the files. Run `boat stop SANDBOX_ID` when done. The one-hour auto-stop is a backstop. An external controller should also stop the guest on timeout or failure.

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

1. Confirm both read the same head and save that ID as `base` on both machines before either writes. Start a read-only mount on A. Publish a change from B. The old mount on A must remain pinned, while a fresh lookup should see the new commit.
2. Take a fresh common base. Create different local files named `edit` outside any mount. Race `./drift replace header.h edit --base "$base"` on both VMs. Require one success and one exit code 3. Both cold readers must agree on the winning bytes. Verify the original ID still resolves.
3. Test a writable mount on A. Advance its branch on B before unmounting A. The failed publish should leave pending.json on A. Use the [recovery procedure](../README.md#optional-linux-mount) on a fresh branch. Verify both histories before discarding the VM.
4. Try interrupted uploads, a full scratch disk, network delays and service timeouts in a disposable environment. Record the last acknowledged commit and verify it from a clean reader. Unpublished mount changes can be lost on a crash. The current overlay has no crash-safe namespace journal.

Apply a retention policy only to disposable test prefixes. The test client never deletes remote objects. Use a separate cleanup identity if needed.

## Bounded autonomous iteration

A trusted controller must be able to run a pinned revision, inspect logs, and open a PR. The script provides the test job. It does not provision infrastructure, schedule runs, merge changes or grant access. Keep Boat control credentials and repository write access on the controller, outside the VMs. Prefer a [restricted, expiring Boat key](https://docs.boat.dev/cli-reference) and a separate short-lived role for real storage. If using GitHub Actions, restrict [AWS OIDC](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) to a trusted ref or protected environment. Avoid a persistent self-hosted runner exposed to [public pull requests](https://docs.github.com/en/actions/reference/security/secure-use).

For a first automated experiment, cap runs at two VMs and an hour per guest. Enforce an independent controller deadline and a limit on launches, storage, requests and egress. Compare a baseline and one change on the same guest, alternating order. Record host CPU, kernel, compiler, code SHA, cache state, request counts, bytes, time to first file and full build time. Measure repeated trials and inspect outliers. Shared CPU scheduling is noisy.

Stop on any incorrect byte, lost acknowledged write, unexpected conflict outcome, runaway resource use or inconclusive result. Keep changes on a review branch. Prioritize the cost of spawning a CLI and SDK worker on each cold FUSE read, then test bounded prefetch on dense compiler workloads and sparse asset reads separately.
