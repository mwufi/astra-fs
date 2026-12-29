# Git status on a pinned Astra v1 mount

**Warm Git status fell from 95.1 ms to 12.9 ms on the same immutable commit** with 60-second kernel metadata timeouts. The improvement requires an explicit snapshot. Writable and read-only branches still revalidate every lookup and follow peer changes. Use a snapshot for a repeatable review or build, and mount a new commit to see newer work.

```sh
python3 -IB scripts/astra_mount.py "$POINT" --read-only --pin "$ASTRA_COMMIT"
```

Use the full Astra commit ID in lowercase hexadecimal (64 characters). The mount reports its commit and a null branch. It keeps direct I/O, the existing verified range reader, default permission checks, private access, noexec, nodev and nosuid. Only attributes, names and negative lookups on an immutable commit receive positive timeouts. Kernel eviction or expiry can bring back lookups. Keep the Git directory and index on local storage.

## Matched experiment

Six fresh synthetic repositories, each with 1,026 files in 32 packages and a local Git directory. Each mode started a new daemon, reset its index with `git read-tree HEAD` and ran `git status --porcelain=v1 --untracked-files=all` three times. Every status was clean. Mode order reversed on alternate trials. The control forced just the three metadata timeouts to zero on the same commit. The timing runs disabled per-request tracing. Cold means a fresh daemon and index. Host caches were left intact.

| Mode | First ms | Repeat ms | Second repeat ms | Repeat daemon CPU ms |
| --- | ---: | ---: | ---: | ---: |
| Read-only branch | 1,378.8 | 100.2 | 112.9 | 88.4 |
| Commit, zero timeouts | 1,515.4 | 95.1 | 102.1 | 85.7 |
| Commit, 60 s | 963.2 | 12.9 | 14.9 | 6.5 |

Values are medians. The cache reduced the first repeat by 86.4% and daemon CPU by 92.4%. Every pair improved, including cold status. First repeat times ranged from 83.42 to 153.88 ms for the control and from 10.76 to 43.53 ms for the cached commit. CPU uses process time between root statfs markers outside the timed Git command. It excludes the Git client and gateway.

## Where the time goes

Three separately traced runs per mode gave identical counts. The writable mount already observes Linux FUSE request headers. The read-only probe counts high-level callbacks without changing the transport.

| Operation | First | Repeat |
| --- | ---: | ---: |
| Writable branch kernel requests, excluding statfs markers | 35,746 | 11,645 |
| Of these, LOOKUP / GETATTR | 13,752 / 17,361 | 4,848 / 6,273 |
| getattr callbacks on either branch or zero-timeout commit | 31,113 | 11,121 |
| getattr callbacks on cached commit | 1,317 | 0 |
| readdir callbacks, all modes | 130 | 130 |
| read callbacks, all modes | 1,029 | 1 |
| HTTP file ranges, all modes | 1,027 | 0 |
| File payload bytes, all modes | 41,260 | 0 |

A fresh index makes Git read tiny files to check contents. The 41,255-byte fixture cost 1,027 individual range responses. The traced writable daemon spent a median 1,112 ms inside those serialized loopback requests, about 1.08 ms each. The page reader combines adjacent misses within a single file. It cannot batch these independent paths. This change saves metadata calls without prefetching or skipping any range checks.

The refreshed local index lets Git trust stable file metadata on repeat. The remaining single read hit the daemon cache. Zero timeouts still made the kernel recheck names and attributes, including ancestors, for 95.5% of warm writable requests. Caching a commit removed those callbacks on repeat. Directory enumeration and normal open, flush and release callbacks remained.

## Writable regression check

The unmodified [full workflow](../../scripts/labs_monorepo.py) ran three times on `ff9e87962c9db38f38cd71d777111244c8e62475` and three times with the candidate. All six matched ext4's Git tree, built before and after editing, verified fsync and close, rejected stale publication and stale-handle writes, and saw the peer edit after remount. The preserved index needed just one five-byte range on remount.

| Full workflow medians | First ms | Repeat ms | Remount ms |
| --- | ---: | ---: | ---: |
| Baseline ext4 | 12.54 | 8.00 | — |
| Baseline live | 2,608.73 | 1,446.96 | 167.42 |
| Candidate ext4 | 8.87 | 6.93 | — |
| Candidate live | 1,094.12 | 121.48 | 119.99 |

These separate batches are correctness controls. Baseline warm status alone varied from 146.50 to 2,007.26 ms on the shared guest. The live timeouts and read path stayed unchanged, so these batches establish no writable speedup. In a separate single-file smoke test on each version, on-mount Git commit and reopen succeeded but sparse export rejected `.git` as a reserved local metadata name.

A simultaneous kernel test warmed positive and negative lookups on two read-only mounts. After a peer replaced one file and created the missing name, the branch showed both changes. The pinned view fetched the original bytes for the first time after that update, denied writes and reopened the same old commit correctly.

## Reproduce

Linux x86-64 7.0.0-44-generic, ext4, Git 2.43.0, Python 3.12.3, mfusepy 3.2.0, libfuse 3.14.0 and Blood 0.0.25. Run unprivileged with /dev/fuse, fusermount3 and a C compiler. The fixture creates a disposable loopback gateway. For the baseline use the exact revision above and copy only [the probe](../../tests/bench_linux_git.py) into its tests directory for tracing.

```sh
blood check
blood test --release --engine native
blood build --release -o drift
export DRIFT_BIN="$PWD/drift"
# Both revisions
python3 -IB scripts/labs_monorepo.py --trials 3 --dotgit 0
python3 -IB scripts/labs_monorepo.py --trials 0 --dotgit 1
# Baseline
python3 -IB tests/bench_linux_git.py --trials 3 --modes live readonly --profile
# Candidate
python3 -IB tests/bench_linux_git.py --trials 3 --modes uncached snapshot --profile
python3 -IB tests/bench_linux_git.py --trials 6 --modes readonly uncached snapshot
export DRIFT_TEST_FUSE=1
for test in test_astra_mount test_linux_metadata test_linux_handles test_astra_live test_fuse_patch_recovery
do
    python3 -IB "tests/$test.py" || exit 1
done
```

[Raw JSONL](monorepo-v2-git.jsonl) wraps each output row in a series label. The full workflows are `baseline` and `candidate`, traces are `profile-base` and `profile-ttl`, paired runs are `timing`, and the two smoke tests end in `-dotgit`. The same native binary served both versions.
