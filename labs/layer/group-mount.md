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
