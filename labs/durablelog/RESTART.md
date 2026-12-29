# Restarting from a sealed Blood log

**The checkpoint bounds replay for one segment and one tail.** With 128 MiB of pack data in the sealed segment, median Linux restart fell from 245.34 to 3.86 ms. Sealing cost 273.01 ms once. A 12 KiB checkpoint let the writer skip almost all prefix reads. The log still needs independently retained state and a rotation protocol before use beyond this lab.

## Cost and scale

[Paired measurements](restart-results.json) compare release builds of the original log (`f4e89b2`) and this prototype (`53f72e2`) using Blood 0.0.25. Each entry below shows milliseconds for fresh CLI processes with warm OS caches. The [harness](restart.py) alternated launch order for 21 pairs per case. Both paths reopened with the final required receipt, took the lock, validated state, flushed file and directory, printed the same status and exited. p95 is the second slowest observation. Seal time is one observation.

| Host | Prefix pack MiB | Batches | Full p50 | Full p95 | Pinned p50 | Pinned p95 | Seal |
|---|---:|---:|---:|---:|---:|---:|---:|
| Linux x86-64 | 4 | 2 | 10.74 | 17.92 | 3.92 | 8.21 | 9.96 |
| Linux x86-64 | 32 | 2 | 64.16 | 74.60 | 3.98 | 5.76 | 61.90 |
| Linux x86-64 | 128 | 2 | 245.34 | 266.26 | 3.86 | 6.88 | 273.01 |
| Linux x86-64 | 4 | 256 | 28.77 | 43.64 | 6.08 | 13.16 | 34.41 |
| macOS arm64 | 4 | 2 | 9.40 | 16.12 | 5.97 | 12.98 | 34.96 |
| macOS arm64 | 32 | 2 | 41.05 | 46.30 | 10.90 | 18.62 | 51.99 |
| macOS arm64 | 128 | 2 | 131.68 | 139.90 | 8.00 | 13.56 | 139.78 |
| macOS arm64 | 4 | 256 | 24.09 | 28.09 | 12.61 | 14.90 | 28.15 |

The harness cloned the original prefix and appended the same 1,085,440-byte batch to each store after sealing one. Inputs were deterministic opaque objects, with 32 KiB of page data and 512 commit bytes per batch. The 256-batch case uses 16 KiB packs, the others 1 MiB packs. Both paths produced identical logical offsets, heads, receipts and sampled historical bytes. The extra storage includes a checkpoint, a new directory and file metadata. Separate Linux `strace` runs measured successful `pread64` bytes from the log files and two `fsync` calls per inspect on each path.

| Prefix bytes | Keys | Checkpoint bytes | Full read bytes | Pinned read bytes |
|---:|---:|---:|---:|---:|
| 4,272,128 | 8 | 4,096 | 5,357,568 | 1,093,680 |
| 33,632,256 | 36 | 4,096 | 34,717,696 | 1,093,680 |
| 134,303,744 | 132 | 12,288 | 135,389,184 | 1,101,872 |
| 13,635,584 | 768 | 73,728 | 14,721,024 | 1,163,312 |

**Costs and misses.** The Linux VM (ext4) and Mac showed timing variation. Two of 21 pinned restarts lost to full replay in the small Mac case. A preliminary Mac run before adding the directory marker had worse p95 for the 256-batch case (66.09 vs 58.63 ms). Sealing a small log can cost more than several restarts save. For 128 MiB, a single reopen plus append took 259.22 vs 12.08 ms on Linux and 140.29 vs 11.55 ms on Mac. These single samples include startup and replay. Steady-state append still uses one stable flush. The experiment excludes external receipt storage, compaction, cold caches, FUSE and v1 publication.

## Ordering, trust and limits

1. `seal DIR RECEIPT` locks `main.wal`, verifies every frame, requires the exact latest receipt and refuses a torn prefix. It flushes the original, writes the [checkpoint](checkpoint.blood) as the start of `.sealing/tail.wal`, flushes file and staging directory, renames the directory to `active` and syncs its parent. Only then does it return a SHA-256 pin. A retry with the same prefix receipt recomputes and compares the checkpoint without overwriting later appends.
2. Keep the pin and latest acknowledged receipt independently. After sealing, run `log --pin PIN inspect DIR RECEIPT` and use the same flag for append, get and repair. Keep older writers away from sealed directories. Unpinned opens reject the installed directory even if its tail file is missing. A pinned open locks the original segment read-only, checks the checkpoint against the supplied pin, checks segment identity, length, change time, signature and final checksum, restores object spans and verifies any earlier receipt against the pinned history or replayed tail. Tail batches chain from the original end offset, checksum and head. Append still requires the exact current receipt and expected head.
3. A 128-byte header, 40 bytes per batch receipt and 81 bytes per unique key round up to 4 KiB. The checkpoint must fit within both 4 MiB and the prefix size. Tail replay is capped at 16 MiB. Duplicate objects can incur up to another tail's worth of byte comparisons. A full tail refuses more writes. There is no second rotation. Repair only truncates a recognizable incomplete suffix at the exact verified receipt, then flushes. Invalid lengths and complete corrupt frames fail closed.
4. **Fast open trusts a stable private directory and immutable prefix.** Device, inode and change time catch ordinary edits but can also invalidate a legitimate copy or remount. Unread media damage can escape startup checks. Reads rehash objects. Repeating `seal` with the saved prefix receipt scans all original bytes and checks the installed checkpoint. Use pinned `inspect` with the latest receipt to check the tail. Detecting loss of the entire active directory or an aligned tail rollback requires independent evidence. Never drop the pin or reseal after suspected loss.

## Validation and reproduction

Both hosts passed 44 root tests, 12 lab tests and release builds. Mac also passed the lab tests with AddressSanitizer. [Fault tests](faults.py) on Linux injected sync failures before and after the directory rename. Retries preserved subsequent writes. [Native tests](checkpoint_tests.blood) cover stale and forged earlier receipts, checkpoint and prefix edits, a missing tail, torn and corrupt appends, full-budget restart and oversized lengths. During review, an impossible oversized header initially looked repairable and a missing tail could expose the old prefix. Both paths now reject those cases. No device power loss was simulated.

A separate check on both hosts used [native v1 fixtures](fixture.py), sealed after four patches and appended four more. Reading all 48 objects back into a disposable directory passed `drift verify main --history` for nine revisions and reproduced the exact 64 MiB checkout. No production code changed.

Use the [private toolchain setup](../../docs/PERFORMANCE-LOG.md#reproduce) with a fresh TMPDIR. From the repo root run

```sh
mkdir "$TMPDIR/base"
git archive f4e89b2 labs/durablelog | tar -xf - -C "$TMPDIR/base"
(cd "$TMPDIR/base/labs/durablelog" && blood build --release -o "$TMPDIR/original")
cd labs/durablelog
blood check
blood test --release --engine native
blood build --release -o "$TMPDIR/log"
python3 -IB faults.py "$TMPDIR/log"
python3 -IB restart.py "$TMPDIR/log" --baseline "$TMPDIR/original"
```

On Linux add `--inject` to the fault command and `--trace` to the restart command. If the original commit is unavailable, omitting `--baseline` measures full and pinned replay in the current binary.
