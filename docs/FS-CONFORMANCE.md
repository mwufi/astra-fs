# POSIX application conformance plan

Run the [suite](../tests/fs_conformance/run.py) from the repository root with Python 3.10+ on macOS or Linux. The default target is the shipping [Mac FileSystem](../mac/Drive/filesystem.py). It uses the [loopback fixture](../tests/drive_contention.py), temporary test credentials, the Python reference store and the actual SQLite journal. Every case starts empty. A separate native temporary directory supplies the expected results.

The default suite requires no mount, account, VM, external service, Blood build or third-party Python package. Keep the system temporary directory on a native local filesystem.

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

On macOS with Python 3.12.8, source `52441c9` had 7 passes and 7 gaps. The truncate and path-validation fixes brought the direct run to 9 passes and 5 gaps. Source `aee3cce` passed the symlink probe. With explicit mtime support on `66a4b10`, the direct run reached **11 passes and 3 gaps**. All 14 cases passed against an ordinary native temporary directory. The direct and native targets also completed 1,000 randomized steps with seed `88071`. The direct and native controls used no Finder volume. The separate kernel regression below uses isolated scratch mounts.

| Case | Required observation | Direct result |
| --- | --- | --- |
| `rename` | Fsync a temporary save, replace a published document across directories, preserve its mode, reopen, then replace another published file and rename to itself. | PASS |
| `directories` | Replace an empty directory with a tree containing both dirty and new files. Preserve descendants through reopen and publication. | PASS |
| `errors` | Match exclusive create, missing source, non-directory parent, nonempty removal, directory cycle and type mismatch errors. Leave the tree unchanged. | PASS |
| `truncate` | Overwrite across a 128 KiB journal boundary, shrink and extend, then truncate to zero. Check zero fill, zero-length writes past EOF, sparse writes and append. | PASS |
| `fsync` | Fsync two edits, recover both from the same journal before publishing and verify them with an empty journal afterwards. | PASS |
| `open-move` | Read, edit, truncate and fsync the original handle after rename. The moved file reflects the changes. | PASS |
| `open-replace`, `open-unlink` | A retained descriptor continues to access the old bytes. Writes through it leave the replacement or recreated name alone. | GAP × 2 for raw drive inodes. The Mac NFS and Linux FUSE regular-file tests below pass through their live callbacks and kernels. |
| `negative-truncate` | Reject negative lengths on pending and published files with `EINVAL`. Preserve the original bytes and reserve `EFBIG` for lengths above the configured upload limit. | PASS |
| `mtime` | Preserve an explicit modification time across fsync and reopen. | PASS |
| `hardlink` | Share an inode and edits, decrement link count on unlink, and keep recreated names independent. | GAP. NFSv3 LINK returns 10004. |
| `symlink` | Read the relative target, write through it, observe a dangling link after deletion and follow the recreated name. | PASS on `aee3cce` for NFSv3 creation, lookup, readlink and removal. Path mode exercises the full application sequence. |
| `normalized-name` | Validate component and descendant byte limits before accepting a create or rename. Preserve existing work across rejection, reopen and publication. | PASS against the drive's source and NFC byte limits. |
| `random` | Compare names, types, modes, lengths, bytes, EOF and selected read ranges after every seeded operation and again from a fresh client. | PASS |

### Regression boundaries

```sh
python3 -IB tests/fs_conformance/run.py --case normalized-name --case negative-truncate --strict
```

A file named `"\u0958" * 43` takes 129 UTF-8 bytes on input and 258 after NFC normalization. Native temporary files can preserve the shorter spelling. The drive stores the expanded spelling. Previously it could acknowledge the save, return an unusable name from `readdir` and leave the journal blocked by a gateway HTTP 400. The drive must reject an overlong component with `ENAMETOOLONG` before creating or moving a file or directory. An exactly 255-byte normalized component must survive publication.

The direct case also builds a 4,091-byte relative file path by inode, avoiding the host's absolute path limit. A directory rename that expands the descendant to 4,096 bytes must leave the branch head, queued edits, names and bytes intact, whether the file is pending or published. A 4,095-byte result must survive publication. Path mode tests the native spelling round trip without imposing drive-specific limits.

## Replay and qualification

1. Run the full native control and the default direct suite on the same host. Review every gap, including known differences, before claiming application compatibility.
2. Run `--case random` with a recorded seed and 1 to 10,000 steps. The default is 128 steps with seed 2728. The generator uses a fixed list of paths, the native tree and a private random number generator. It mixes positional reads and writes, append, truncate, exclusive creation, rename, removal, chmod, fsync, reopen and publication. Counts exclude setup and the final verification.
3. Replay a failure using the same seed and the reported step number as `--steps`. A shorter run always ends with a final verification. Check whether the first discrepancy occurred during an edit, recovery or publication. Reduce the prefix to a fixed case before changing the implementation.
4. For kernel-specific release claims, run the optional path suite on an isolated test volume and retain that report separately. A retained drive inode only approximates an open descriptor. The class exposes no open or release callback, and a kernel client can implement additional lifetime behavior. For links the suite exercises the native reference first, then sends RPCs to the [in-process NFSv3 dispatcher](../mac/Drive/nfs.py).

A direct `fsync` protects a local journal edit. Publication drains a bounded queue with `synchronize(force=True)`, checks for conflicts and reopens the branch with a fresh journal and empty caches. Orderly reopen does not simulate a crash or power loss. Append is sequential. These checks do not establish concurrent append atomicity, distributed locking, memory mapping, Finder sidecar persistence or full POSIX certification. See the [drive recovery and contention tests](TEST-LAB.md) for separate coverage.

## Retained descriptors on macOS

On Darwin 27.3.0 the NFSv3 client kept the original descriptor working through both open-unlink with recreation and open-replace. The kernel looked up a missing name such as `.nfs.20051025.fee3`, renamed the open regular file into that slot in the same directory and sent REMOVE on last close. Direct inode tests bypass this kernel behavior and still report `ESTALE`.

On `71baa86` and `aee3cce` each kernel case published one temporary name while open. The final head was clean, yet an earlier revision still contained the four bytes written after unlink or replacement. These tests force publication while the descriptor is open. They do not measure how often this timing occurs in ordinary use. Existing history remains unchanged.

Run the [in-process RPC tests](../tests/fs_conformance/nfs_retained.py) without mounting anything. They cover sparse edits without a download, durable local writes, failed deletion, name reuse, peer conflicts, ancestor moves and recovery after abrupt process exit.

```sh
python3 -IB tests/fs_conformance/nfs_retained.py
DRIFT_BIN="$PWD/drift" python3 -IB tests/fs_conformance/nfs_retained.py
```

Run the [kernel regression](../tests/fs_conformance/kernel_handles.py) as a regular macOS user. The explicit flag enables two temporary, writable, non-browsable NFS volumes in sequence. Each uses a private socket and its own disposable loopback store. The test never touches Finder Favorites or an existing workspace. It uses normal eject, verifies detachment and removes the empty mountpoint without recursive cleanup.

```sh
python3 -IB tests/fs_conformance/kernel_handles.py --mount
python3 -IB tests/fs_conformance/kernel_handles.py --mount --bin ./drift
```

A separate client process holds the original descriptor through a read, positional write, truncate, fsync and forced publication. The test checks the replacement while the old descriptor is live, then closes it and compares a fresh journal with the native control. It also checks the paths and bytes of every file in every revision back to the initial commit. With retention enabled, both the reference and native Blood gateways passed. The 7 open-unlink revisions and 9 open-replace revisions per run contained **zero temporary names and zero retained writes**.

At `54f042e`, `fstat` still reported one link on the old descriptor and `fchmod` advanced its modification time. The kernel regression now requires zero links on the held descriptor and one on the replacement. Changing the old mode must preserve its data modification time and the replacement's mode. A recovered file on a fresh mount, or a conflict copy explicitly renamed back into use, reports one link.

### Scope and recovery

NFSv3 sends no explicit indication of intent. The adapter recognizes a same-directory rename of a regular file into a vacant name matching `\.nfs\.[0-9a-f]{8}\.[0-9a-f]{4,5}` following one of the 64 most recent matching negative lookups. Ordinary creates, unprobed renames and other `.nfs` names still publish. A user reproducing the exact sequence can also trigger retention. Clients with a different naming convention or probe sequence can still publish their temporary names.

The drive conditionally deletes the original published path and keeps the immutable source reference and dirty extents locally. An auxiliary SQLite table associates retention with the edit key in the same transaction as the local name change. The drive limits retained edits and outstanding kernel removal guards to 8,192 each. The `pending` count includes `retained` edits. Forced sync still publishes other work. Last close removes the matching local edit without a remote commit. A stale REMOVE cannot delete a peer's replacement.

If the process exits before REMOVE, reopen the same workspace with the updated drive and show hidden files. Inspect the temporary file or its conflict copy. Rename it to an ordinary name to publish it, or delete it if no longer needed. Renaming an ancestor keeps the hold in place. Resolve retained files before downgrading the drive because older versions ignore the retention table.

## Linux live descriptors

The [Linux handle suite](../tests/test_linux_handles.py) uses the live callbacks directly. The second command adds real kernel mounts in disposable directories on a Linux host with FUSE 3 and mfusepy installed. Run as an ordinary user.

```sh
python3 -IB tests/test_linux_handles.py
DRIFT_TEST_FUSE=1 python3 -IB tests/test_linux_handles.py
```

At `54f042e`, unlink and rename-over preserved regular-file reads, writes and truncation. Both `os.utime(fd, ns=...)` and `os.fchmod(fd, ...)` failed with `ENOENT` on the retired file. Linux can issue SETATTR without a file handle, leaving libfuse to pass its private name. The regression checks that this request reaches the retained inode, an ordinary lookup cannot open the alias, and a late request cannot change a replacement. Permission-only changes preserve the previous modification time on dirty and unlinked files.

**Remaining gaps.** The direct Mac class has no open or release lifecycle. Its two stale-inode probes and unsupported hard links still count as three gaps. The regular-file results do not cover deleted directories. On Linux FUSE, open an empty directory with `O_DIRECTORY`, remove and recreate it or rename another empty directory over it, then try `fstat`, `listdir` or `fsync` on the old descriptor. All three returned `ESTALE`. The first two failed before the bridge received a callback. The test mount never redirected the descriptor to the new directory.

## Independent NFSv3 symlink gate

Run the [NFS probes](../tests/fs_conformance/nfs_links.py) separately. They use a generated native tree and a disposable local store. No kernel mount is required. The default command uses the reference gateway. The second selects a trusted native Blood executable for the gateway's reads and publications.

```sh
python3 -IB tests/fs_conformance/nfs_links.py
python3 -IB tests/fs_conformance/nfs_links.py --bin ./drift
```

The test client encodes NFSv3 requests and decodes replies independently of the server. It tests these behaviors through complete in-process RPC calls.

- Existing and dangling links are seeded before gateway startup. LOOKUP, GETATTR and READLINK must preserve the link type, UTF-8 byte length and relative target. READLINK on a regular file returns NFS3ERR_INVAL. FSINFO advertises FSF3_SYMLINK.
- The client resolves the returned target from the containing directory, then sends WRITE and COMMIT to the file handle it found. The edited file and a same-named file at the root must match the native fixture after local recovery and cold publication.
- SYMLINK must preserve leading parent steps within the workspace. From `folder/parent`, `../files/動画` reaches the root fixture. The npm-style link `node_modules/.bin/tool` must retain `../pkg/bin/tool` across publication.
- Reject duplicate creation, absolute or empty targets, escapes such as `../../outside` from `folder/escape`, parent steps after potentially linked components, embedded NUL and invalid UTF-8. Check that no new path, queued edit or branch change remains. A read-only export must reject creation.

All nine methods passed against the reference gateway on `aee3cce`. Unsupported operations fail here even when the general suite classifies them as gaps. Run individual methods by appending their names, for example `LinkTests.test_client_write_through`.
