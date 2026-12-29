# POSIX application conformance plan

Run the [suite](../tests/fs_conformance/run.py) from the repository root with Python 3.10+ on macOS or Linux. The default target is the shipping [Mac FileSystem](../mac/Drive/filesystem.py). It uses the [loopback fixture](../tests/drive_contention.py), temporary test credentials, the Python reference store and the actual SQLite journal. Every case starts empty. A separate native temporary directory supplies the expected results.

No mount, account, VM, external service, Blood build or third-party Python package is required. Keep the system temporary directory on a native local filesystem.

```sh
python3 -IB tests/fs_conformance/run.py
python3 -IB tests/fs_conformance/run.py --case random --seed 88071 --steps 1000 --strict
python3 -IB tests/fs_conformance/run.py --case rename --case fsync --json
```

## Reading a result

- **PASS** means all comparisons in that case succeeded.
- **GAP** identifies a particular observed difference on the direct drive. The runner executes these probes on every full run. A gap is never counted as a pass.
- **FAIL** means an unexpected result, including an unexpected errno, failed setup or failed cleanup. The runner prints the failing step and continues with independent cases.

By default a failure exits 1. **Use `--strict` for a conformance gate** so any gap also exits 1. Argument errors exit 2. Use `--json` for a single report on stdout. Tracebacks and the gateway client's upload progress go to stderr. Record the Git revision, OS, Python version, target and report together.

## Optional ordinary path

`--path` switches the target to real OS operations under an existing, writable scratch directory. The example exercises a temporary local directory. A disposable test mount can supply the directory when kernel behavior is under test. Use only a trusted scratch location. Writes and deletions on a syncing mount can enter its history.

```sh
(
    scratch=$(mktemp -d) || exit 1
    trap 'rmdir "$scratch"' EXIT
    python3 -IB tests/fs_conformance/run.py --path "$scratch" --strict
)
```

The runner creates and cleans up a unique child per case. It never mounts or unmounts anything, starts no gateway in this mode and leaves sibling files alone. Every path-mode operation uses real descriptors or paths. Journal reopen and publication checkpoints become fresh directory scans and file opens, labeled `rescan` in random counts. No remote durability claim follows from this mode. Unsupported operations on a supplied path fail the case.

## Test matrix

The baseline below is for macOS, Python 3.12.8 and source `52441c9`. The direct run had **7 passes and 7 gaps**. All 14 cases passed against an ordinary native temporary directory. The direct and native targets also completed 1,000 randomized steps with seed `88071`. No Finder volume was involved.

| Case | Required observation | Direct baseline |
| --- | --- | --- |
| `rename` | Fsync a temporary save, replace a published document across directories, preserve its mode, reopen, then replace another published file and rename to itself. | PASS |
| `directories` | Replace an empty directory with a tree containing both dirty and new files. Preserve descendants through reopen and publication. | PASS |
| `errors` | Match exclusive create, missing source, non-directory parent, nonempty removal, directory cycle and type mismatch errors. Leave the tree unchanged. | PASS |
| `truncate` | Overwrite across a 128 KiB journal boundary, shrink and extend, then truncate to zero. Check zero fill, zero-length writes past EOF, sparse writes and append. | PASS |
| `fsync` | Fsync two edits, recover both from the same journal before publishing and verify them with an empty journal afterwards. | PASS |
| `open-move` | Read, edit, truncate and fsync the original handle after rename. The moved file reflects the changes. | PASS |
| `open-replace`, `open-unlink` | A retained descriptor continues to access the old bytes. Writes through it leave the replacement or recreated name alone. | GAP × 2. The retained inode returns `ESTALE` on read. |
| `negative-truncate` | Reject negative lengths on pending and published files with `EINVAL`. Preserve the original bytes and reserve `EFBIG` for lengths above the configured upload limit. | Fixed since baseline. The direct case requires both error codes. |
| `mtime` | Preserve an explicit modification time across fsync and reopen. | GAP. The clean file reverts to the publication time. |
| `hardlink` | Share an inode and edits, decrement link count on unlink, and keep recreated names independent. | GAP. NFSv3 LINK returns 10004. |
| `symlink` | Read the relative target, write through it, observe a dangling link after deletion and follow the recreated name. | GAP. NFSv3 SYMLINK and READLINK return 10004. |
| `normalized-name` | A successfully created and synced name should remain addressable and publishable. | GAP. A queued file cannot publish after normalization. |
| `random` | Compare names, types, modes, lengths, bytes, EOF and selected read ranges after every seeded operation and again from a fresh client. | PASS |

### Reproduce an unpublishable edit

```sh
python3 -IB tests/fs_conformance/run.py --case normalized-name --strict
```

1. Create a file named `"\u0958" * 43` and write four bytes. The spelling supplied to `create` is 129 UTF-8 bytes.
2. Fsync, close and reopen the same journal. The bytes are readable by inode.
3. The NFC spelling from `readdir` is 258 bytes. Passing that spelling to `lookup` returns `ENAMETOOLONG`.
4. Forced publication returns HTTP 400 with `invalid relative path`. One edit remains pending.

This can block publication of an accepted save. Successful round-trip is the native outcome. If the drive must enforce its 255-byte component limit, rejecting the expanded spelling at create time must leave the queue empty. The case reports that outcome separately from the blocked save.

## Replay and qualification

1. Run the full native control and the default direct suite on the same host. Review every gap, including known differences, before claiming application compatibility.
2. Run `--case random` with a recorded seed and 1 to 10,000 steps. The default is 128 steps with seed 2728. The generator uses a fixed list of paths, the native tree and a private random number generator. It mixes positional reads and writes, append, truncate, exclusive creation, rename, removal, chmod, fsync, reopen and publication. Counts exclude setup and the final verification.
3. Replay a failure using the same seed and the reported step number as `--steps`. A shorter run always ends with a final verification. Check whether the first discrepancy occurred during an edit, recovery or publication. Reduce the prefix to a fixed case before changing the implementation.
4. For kernel-specific release claims, run the optional path suite on an isolated test volume and retain that report separately. A retained drive inode only approximates an open descriptor. The class exposes no open or release callback, and a kernel client can implement additional lifetime behavior. For links the suite exercises the native reference first and probes the [in-process NFSv3 dispatcher](../mac/Drive/nfs.py) because the class has no link operations.

A direct `fsync` protects a local journal edit. Publication drains a bounded queue with `synchronize(force=True)`, checks for conflicts and reopens the branch with a fresh journal and empty caches. Orderly reopen does not simulate a crash or power loss. Append is sequential. These checks do not establish concurrent append atomicity, distributed locking, memory mapping, Finder sidecar persistence or full POSIX certification. See the [drive recovery and contention tests](TEST-LAB.md) for separate coverage.
