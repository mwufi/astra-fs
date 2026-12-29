# CPU cost of durable 4 KiB writes

Each Astra publication creates a readable revision and advances a branch.
The [matched Linux mount experiment](LSVD-BENCHMARK.md) measured median
4 KiB publication times of 52.49 ms for Astra at `25aa1a1` and 2.78 ms for
LSVD. Publishing a batch of 128 spread writes took 161.10 ms and 23.51 ms
respectively. Those are **wall times** through the guest disk barrier. The
recorded data omit LSVD process CPU, so they cannot give a CPU ratio.

This experiment isolates the Blood engine. Two changes reduce its CPU work
without changing the [v1 format](FORMAT.md).

* [Packer](../write.blood) uses the freshly computed chunk SHA-256 as the
  pack ID when their bytes are identical. A second append invalidates the ID.
  A deduplication hit appends nothing. Multi-item packs and retries without a
  cached ID still hash all the bytes. The patcher verifies the original
  frames before changing them.
* [ID validation](../format/layout.blood) checks 16 bytes at a time using
  Blood's portable SIMD operations. Exact byte lengths, lowercase ASCII and
  rejection of non-hex input are unchanged. The page decoder and encoder
  both still validate entries.

The initial push uses Gear to find chunk boundaries. [Sparse patches](PATCHES.md)
use the existing frame map. In the original frame writer a typical edit
verified a 128 KiB frame, hashed its replacement and hashed the same bytes
again at pack flush. Reuse reduces those 384 KiB to 256 KiB, excluding page
and descriptor hashes. The newer writer at `e0d5c7c` can keep unchanged
sides of a verified frame, so a single 4 KiB update often has far fewer
bytes to hash at flush.

## Replaying the LSVD inputs

Each round starts from a fresh store for each binary. It runs the same
edits at queue depth one, alternating which binary goes first on every
publication. Each publication starts a CLI process, applies one
`PATCH/1` manifest, publishes the pack, page and descriptor and conditionally
advances the local branch. The normal file and directory syncs are included.
The timer stops after process exit. The OS page cache stays enabled and the
Astra read cache is off. FUSE, the local journal, gateway HTTP and guest-wide
`syncfs` are outside this engine test. The CLI results cannot be divided by
the mount timings above.

The driver uses the [lab generator](../scripts/lsvd_lab/workload.py)
directly. Seed 4531 gives a 64 MiB high-entropy image and the same 4 KiB
offsets and payloads as the mount comparison. `lsvd-sync` publishes the
first 32 separately, following [the barrier probe](../scripts/lsvd_lab/barriers.py).
`lsvd-batch` publishes all 128 disjoint writes once, sorting the ranges
as required by the patch manifest.

| Frame writer | Trace | Mean pack bytes read / written per publication | Single-item packs | Duplicate SHA-256 bytes avoided per replay |
| --- | --- | ---: | ---: | ---: |
| Original | 32 publications | 133,184 / 133,184 | 31 | 3,999,746 |
| Original | One batch | 13,524,509 / 13,524,509 | 0 | 0 |
| Reuse unchanged sides | 32 publications | 130,517 / 15,424 | 31 | 366,594 |
| Reuse unchanged sides | One batch | 13,524,509 / 4,084,638 | 0 | 0 |

The two digest changes alone leave object sizes and pack traffic unchanged.
The smaller writes in the last two rows come from the separate frame writer
change. A batch still pays for a full pack digest. Both writers produced
the lab's expected final batch SHA-256
`dd9ddaaf7cd48bf29ed7e37d445f20859a09226c26d492ccdefea7dc31ca02bc`.

Each cell below is the mean in milliseconds per publication over three
rounds, before → after just the digest changes. Process CPU combines user
and system time. The original frame writer is based on `3bb9b67`. The
second comparison uses `54f042e` with and without the same two changes.

| Frame writer | Trace | Mac CPU | Linux CPU | Mac wall | Linux wall |
| --- | --- | ---: | ---: | ---: | ---: |
| Original | 32 publications | 7.033 → 6.940 | 6.200 → 6.198 | 127.94 → 127.70 | 48.55 → 50.62 |
| Original | One batch | 32.768 → 31.743 | 45.135 → 46.245 | 200.61 → 193.36 | 214.05 → 164.39 |
| Reuse unchanged sides | 32 publications | 6.804 → 6.644 | 4.675 → 4.626 | 109.92 → 107.63 | 48.90 → 51.06 |
| Reuse unchanged sides | One batch | 23.836 → 24.491 | 30.482 → 31.238 | 189.06 → 184.06 | 113.00 → 102.06 |

For the newer writer, process CPU fell slightly on single publications
and rose slightly on batches. With just three batch samples per build
on shared hosts, wall-time variation exceeds the expected digest savings.
Neither these figures nor the isolated codec results explain the large
mount latency gap. The [route timings](LSVD-BENCHMARK.md#completion-costs)
show the additional work in the journal, publisher and gateway.

## Random overwrites across the entire image

The `random` control publishes 128 individually sampled 4 KiB edits to a
different 64 MiB incompressible image, with one durable commit per edit.

These are means in milliseconds per write over four rounds per binary
(three trials and a confirmation run). The baseline was `3bb9b67` with
Blood 0.0.25 in generic release mode. The candidate adds both changes above.
CPU columns use child-process resource usage. Wall time includes process
launch, waiting for stable writes and contention on the shared hosts.

| Host | Build | User CPU | System CPU | Wall |
| --- | --- | ---: | ---: | ---: |
| macOS 27.3.1, M4 Pro | Baseline | 1.741 | 5.934 | 146.42 |
| macOS 27.3.1, M4 Pro | Candidate | 1.653 | 5.955 | 145.68 |
| Linux 7.0, x86-64 VM | Baseline | 1.914 | 2.218 | 40.60 |
| Linux 7.0, x86-64 VM | Candidate | 1.780 | 2.116 | 39.43 |

User CPU fell by 5.0% on the Mac and 7.0% on Linux. Total process CPU fell
by 0.9% and 5.7%, respectively. The first three Mac rounds averaged 154.75
versus 157.28 ms wall time. The fourth averaged 121.42 versus 110.88 ms.
Linux baseline rounds ranged from 17.34 to 51.37 ms. These results do not
establish a repeatable wall-time improvement.

Each replay avoided hashing **16,034,945 bytes** across 125 single-item packs.
Both builds averaged 131,417 pack bytes each way per overwrite, plus about
22,933 bytes read and 22,953 written for metadata. The engine counters measure
logical traffic. The final page held 522 locators in 84,239 bytes of
JSON, compressed to about 23.1 kB. All runs yielded the same final image SHA-256
`bc75ff4dbdddfe815ea12a21c4153fde50315b63834cbd748ff403bab0b76706`.

## Where the CPU goes on the random control

The [Blood profiler](../bench/patch_cpu.blood) runs after verification. The
table shows microseconds per operation from the confirmation run. Each value
is the median of nine alternating measurements, each averaging 500 calls
against the same input bytes. These are elapsed times in a tight loop.
Codec times include compression or inflation and entry checks, so adding
the columns or rows would double count work.

| Operation | Mac before | Mac after | Linux before | Linux after |
| --- | ---: | ---: | ---: | ---: |
| 128 KiB SHA-256 and hex | 51.35 | 52.15 | 91.98 | 88.29 |
| Compressed page SHA-256 and hex | 9.20 | 9.32 | 16.51 | 18.09 |
| Commit SHA-256 and hex | 0.11 | 0.11 | 0.24 | 0.24 |
| Check all page entries once | 20.13 | 1.98 | 56.62 | 5.89 |
| Deflate, level 1 | 91.80 | 92.96 | 168.85 | 179.34 |
| Inflate | 45.90 | 44.77 | 75.31 | 76.12 |
| Full page encode | 125.65 | 108.34 | 274.86 | 243.67 |
| Full page decode | 127.02 | 106.00 | 262.88 | 202.97 |

The engine uses `std.crypto.sha256`, `std.enc.hex_32` and
`std.compress.deflate`. The binaries linked only the ordinary system
runtime per `otool -L` and `ldd`. Both generic and native builds contained
SHA instructions on each architecture, consistent with the
[Blood CPU dispatch documentation](https://github.com/anomalyco/blood/blob/v0.0.25/docs/blood-defaults.md#cpu).
Disassembly alone cannot identify the path taken at runtime.

One diagnostic baseline replay per CPU setting gave generic versus native
user CPU of 1.857 versus 1.731 ms on the Mac and 1.590 versus 1.561 ms on
Linux. Wall times were 46.44 versus 48.23 ms and 12.67 versus 16.59 ms
respectively. Host load varied considerably. These samples offer little
reason to require a particular CPU or add an external library. The shipping
CPU setting and codec are unchanged.

## Why the durability boundary matters

The [LSVD paper, sections 3.1–3.2 and 4.2.1](https://asch.cz/pubs/22-eurosys.pdf#page=4)
describes a CRC over an ordered local log record. A commit barrier can finish
on the cache SSD. Backend objects combine roughly 4–32 MB of writes later.
That arrangement avoids rebuilding a full immutable metadata page and
publishing a branch for each 4 KiB write. The repository's
[LSVD comparison](LSVD-BENCHMARK.md#what-the-comparison-measures) uses a
local object backend with a common guest barrier and cold restoration of
backing objects. It measures a different completion point from the paper's
in-cache workloads. No new LSVD process was launched for this CPU study.

## Reproduce

Use Python 3.10+ on Unix and the pinned Blood compiler. Run from a checkout
containing the LSVD lab and use a local disk for `TMPDIR`. The following
builds the original frame writer before and after just the digest changes.
For the newer writer, set `revision=54f042e`. The script then reverses
the diff in `before` and keeps `after` unchanged.

```sh
set -eu
work=$(mktemp -d "${TMPDIR:-/tmp}/astra-cpu.XXXXXXXX")
trap 'rm -r -- "$work"' EXIT
export BLOOD_CPU=generic BLOOD_DAEMON=0 BLOOD_TOOLCHAIN=local
export BLOOD_HOME="$work/home" BLOOD_CACHE_DIR="$work/cache"
revision=3bb9b67
git diff 7c89172 13a79ff -- '*.blood' > "$work/digests.patch"
for variant in before after; do
    mkdir -p "$work/$variant/bench"
    git archive "$revision" -- '*.blood' | tar -xf - -C "$work/$variant"
    cp bench/patch_cpu.blood "$work/$variant/bench/"
    (
        cd "$work/$variant"
        case "$revision/$variant" in
            3bb9b67/after) git apply "$work/digests.patch" ;;
            54f042e/before) git apply -R "$work/digests.patch" ;;
        esac
        blood build --release -o drift
        blood build --release drift.bench.main -o profile
    )
done
for trace in lsvd-sync lsvd-batch random; do
    rounds=3
    if [ "$trace" = random ]; then rounds=4; fi
    python3 -IB tests/bench_patch_cpu.py "$work/before/drift" "$work/after/drift" \
        --trace "$trace" --rounds "$rounds" --profile "$work/before/profile" "$work/after/profile"
done
```

For the random control the [driver](../tests/bench_patch_cpu.py) seeds the
image with Python's `Random(137)` and offsets and replacement blocks with
`Random(312)`. It excludes setup, manifest generation and post-run verification
from the write timer. It verifies both pins, reads back both full images,
checks branch ancestry and independently hashes each descriptor, page and
distinct pack. Each line of JSON includes per-publication means, wall-time p50
and p95, totals for single-item packs and optional kernel timings in nanoseconds.
