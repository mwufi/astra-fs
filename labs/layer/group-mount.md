# Threaded FUSE lab

Pass `--group-sync` to [layer_mount.py](../../scripts/layer_mount.py) to enable threaded mfusepy callbacks and [GroupLayer](../../scripts/layer_group.py) on one native worker. The default still uses a single callback thread and the original client. Both modes keep direct I/O, zero cache timeouts, default permission checks, private access, noexec, nodev and nosuid.

Release retires the handle before waiting for callbacks already using it. Reads and barriers wait for the set of writes pending at admission. Native calls run outside the handle lock. A successful barrier clears dirty state only if its write generation still matches. A racing write may cause an extra clean barrier on close. Failed barriers propagate to callers and leave dirty state intact.

On Mac the six [callback tests](../../tests/test_parallel_layer_mount.py) passed five consecutive runs. Eight overlapping fsync, fdatasync and flush callbacks shared one native SYNC on success and one on injected failure. All eight callers saw EIO on failure. Eight writers also exercised 96 handle lifetimes with exact fresh-observer readback. These checks use synthetic data and no kernel mount. Kernel scheduling determines how many requests overlap in practice.

## Verify on disposable Linux

Use an ordinary user with /dev/fuse, fusermount3, mfusepy 3.2 and Blood 0.0.25. Run from the repository root with a private writable `TMPDIR` outside any mount.

```sh
export ASTRA_LAYER_BIN="$TMPDIR/astra-layer"
(cd labs/layer && blood build --release -o "$ASTRA_LAYER_BIN")
DRIFT_TEST_FUSE=1 python3 -IB tests/test_parallel_layer_mount.py
DRIFT_TEST_FUSE=1 python3 -IB tests/test_layer_mount.py
```

The first command after the build should run 11 tests with no skips. Five exercise the threaded kernel mount, including concurrent writes across two inodes, duplicate close, independent observer reads and SIGKILL followed by cold replay. The second suite checks the single-threaded default. The kernel tests make no assumption about the number of grouped requests.

## Check grouped fsync measurements

Run `python3 -IB tests/test_layer_group_bench.py` before the [mounted benchmark](group-benchmark.md). With `ASTRA_LAYER_BIN` set, the tests also run both callback modes against the native helper without mounting a filesystem.

A missing initialization marker can fail even a clean sync. Each fault probe first stages eight distinct replacements, reads all eight through their mounted handles and checks that the committed WAL is unchanged. Only then does it remove the marker and request sync. The artifact records the eight readback hashes in `staged`.

Each timed row records zero-based writer indices in WAL order in `wal_writers`. Split this list by the existing `batches` sizes. Each round must include each writer once. Each batch must admit a publication time in WAL order, after all its writes started and before any member returned from fsync. A peer can publish a write before its caller returns from pwrite. Both collection and offline verification check these bounds. They can rule out impossible timings, but cannot establish the actual instant of publication or power-loss durability. Verify older artifacts with the exact driver revision that collected them.

## Run the v2 lab suite on Mac or Linux

[check-layer.sh](../../scripts/check-layer.sh) uses prebuilt binaries and Python 3.10+ with `-IB`. Run as an ordinary user with a private writable temporary directory. The script stops at the first failure and installs nothing. From the repository root, set the executable paths and run the default suite.

```sh
export ASTRA_LAYER_BIN="$TMPDIR/astra-layer"
export ASTRA_PACK_BIN="$TMPDIR/astra-pack"
scripts/check-layer.sh
```

To build missing binaries with Blood 0.0.25, use `(cd labs/layer && blood build --release -o "$ASTRA_LAYER_BIN")` and `(cd labs/layer_sync && blood build --release -o "$ASTRA_PACK_BIN")` with absolute paths. The default suite covers the local protocol, corruption and recovery, grouped sync, both mount adapters' callbacks, pack export, publication, replay, checkpointing and two-peer exchange. It uses temporary fixtures and in-memory object storage.

| Optional flag | Added coverage | Prerequisites |
| --- | --- | --- |
| `DRIFT_TEST_FUSE=1` | Single-threaded and grouped kernel mounts, including crash replay | Linux, accessible /dev/fuse, fusermount3, mfusepy 3.2 |
| `ASTRA_TEST_STRACE=1` | Native fault injection, replay errors and metadata syscall counts | Linux with strace and permission to trace child processes |
| `DRIFT_TEST_MOTO=1` | Conditional S3 requests against a loopback server using synthetic credentials | boto3 and moto[server] in the active Python environment |

Flags default to zero and can be combined. For all checks on a prepared Linux guest run

```sh
DRIFT_TEST_FUSE=1 ASTRA_TEST_STRACE=1 DRIFT_TEST_MOTO=1 scripts/check-layer.sh
```

At `f12c1ff` the default Mac run passed 150 unittest cases and skipped 12. Moto enabled two more cases. Both runs also passed the standalone layer protocol and APACK01 checks. Fault tests deliberately cause worker error messages. Check the suite exit status.
