# Astra FS 0.3.0 verification

**The pinned release passed on two independent Boat guests on 28 December 2026.** The strongest end-to-end check used Astra FS itself. Guest A published the 82-file source tree. Guest B mounted it from A’s S3 gateway, ran the native tests, rebuilt the CLI and proposed the executable with a checksum. A reviewed only the `build/` change, published it, mirrored the three-commit history and ran the restored binary without S3 credentials. B independently checked the result. Every rebuilt CLI matched the original bytes.

| Identity | Value |
| --- | --- |
| Tested Git revision | `c657f0d6db82e03f42d6ddc116da4e87de3037db` |
| Baseline | `754f8f58490f74b94b77578696c516031bc3bbf7` |
| Linux x86-64 executable SHA-256 | `1f783ce553caa758bc0ecf2d8b1f8e1842a1a6b699e263374d11f7bbed2d5d8c` |
| Linux package SHA-256 | `6a7d2bff008f001ebd827c1306b792fcb31a94d596418549fa454c1efdabbcff` |
| Environment | Ubuntu 24.04.4 LTS, Linux 7.0.0-44-generic, AMD EPYC, 4 shared vCPUs per guest |
| Toolchain | Blood 0.0.25, generic release target, Clang 18.1.3, GCC 13.3.0, Python 3.12.3 |

The [public source commit](https://github.com/mwufi/astra-fs/commit/fa3f8b77920d76253aa85329e9cd7e19c6fa72fa) has the identical Git tree as the tested local revision. Publication used GitHub’s no-reply identity. The original archive digest refers to the local revision.

The [machine-readable report](benchmarks/boat.json) records the source archive digest, binary identity, peer results, counters and test totals. The evidence was added after the tested revision. The [lab guide](TEST-LAB.md) describes the controller and its guest limits.

## What passed

- **Per guest** the baseline passed 19 native and 13 Python tests. The release passed 21 native and 86 Python tests plus the standalone kernel, HTTP, S3 and application checks below. Both builds came from the same verified Git archive. The release native suite also passed on B with each of `--asan`, `--ubsan` and `--guard`.
- **Two clients** used a separate disk-backed VersityGW 1.12.0 server on A through loopback and private SSH forwards. A pinned read-only mount kept its old bytes after B advanced the branch. Two conditional writers raced from a common head. A succeeded and B returned conflict 3. In a separate race B advanced the branch, A’s writable unmount failed as expected and A recovered its pending checkpoint to `rescue`. Both peers verified the two histories. They then published disjoint proposals and agreed on the integrated ID after a scoped batch, cursor paging and cold reads.
- **Failures** included a truncated source, a same-length file swap, corrupt or missing packs, a full private tmpfs, dropped uploads, a 503 response, SDK read timeout, delayed responses and a lost acknowledgement. The loopback HTTP proxy observed zero branch writes during preview, one for a two-proposal batch and no replay of the successful write whose response it dropped. An intervening writer between ETag read and PUT won. The unpublished candidate remained recoverable.
- **Agent access** covered real MCP stdio sessions, branch and subtree restrictions, stale edits, binary transfers and an independent cold checkout through Moto. Eight competing integration plans yielded exactly one complete winner.
- **Kernel behavior** covered editor saves, append, rename flags, symlinks, Git, SQLite rollback and WAL, forced process termination after sync, and recovery checksums. The release compared 600 seeded edits per guest and another 10,000 edits on B against an ordinary directory, including cold restoration of both revisions.
- **Distribution** used a fresh extraction of the packaged archive on A. File checksums, the native demo, the eight-workspace demo and the documented branch, integration and backup procedures passed.

## Coordination under contention

These are generated workspaces with eight concurrent workers on a directory store. Each worker checked out one directory and published a header and a note. The comparison includes review and integration. Workspace creation, independent verification and program compilation are outside the timed interval. Independent merges deliberately start with shared bases and retry stale attempts. A group publication checks the same proposal IDs, creates the same logical tree and moves its destination once.

| Workspaces | Trials | Independent merges | One reviewed batch | Verified commits per result | Compiled output |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 64 | 3 | 1.381 s | 0.185 s | 129 | 2,080 |
| 128 | 1 | 3.360 s | 0.664 s | 257 | 8,256 |

The 64-workspace row uses medians. The independent runs retried 418, 405 and 415 stale attempts. The 128-workspace trial used the demo’s internal exercise function to reach the plan limit. The public example accepts up to 64 workspaces. Each result retained all proposal commits. No benchmark result is a latency guarantee.

## Kernel mount performance

Each cell is the median of three trials with rotating order, a new mount, no application disk cache and the OS page cache left alone. The dense workload mounted a generated source tree, read the first file, compiled and executed a C program, and compared the entire tree. Sparse trials sampled 192 bytes at three positions in a 3 MiB asset. Time includes mounting and checks, excluding unmount. GETs and bytes are logical engine operations, including metadata.

| Backend and workload | Reader | First file | Total | GETs | Bytes read |
| --- | --- | ---: | ---: | ---: | ---: |
| [Local, 2,049 files](benchmarks/local-mounted.json) | Legacy processes | 74 ms | 4,468 ms | 12,306 | 84,447,824 |
| Local, 2,049 files | Persistent ranges | 72 ms | 393 ms | 4,110 | 16,987,368 |
| Local, 2,049 files | Pack prefetch | 62 ms | 391 ms | 18 | 16,987,368 |
| [S3 gateway, 49 files](benchmarks/gateway-mounted.json) | Legacy processes | 753 ms | 12,400 ms | 150 | 323,290 |
| S3 gateway, 49 files | Persistent ranges | 308 ms | 498 ms | 52 | 200,643 |
| S3 gateway, 49 files | Pack prefetch | 250 ms | 283 ms | 4 | 200,643 |
| S3 gateway, sparse | Persistent ranges | 208 ms | 216 ms | 7 | 456,584 |
| S3 gateway, sparse | Pack prefetch | 264 ms | 267 ms | 4 | 3,147,225 |

The dense gateway test ran on A against its loopback gateway. The dual-guest correctness test used the tunnel. The legacy control selected `--legacy-reader` in the same build. Its local dense run started 4,100 readers. Both persistent modes used one reader. Pack prefetch cut request counts but moved 6.9 times as many bytes on the sparse workload. Range reads remain the default.

## Checkout and large files

Each guest also ran 24 local Blood and Python checkouts with the [standard fixture](../scripts/build_fixture.py). All 48 restored and compared 2,049 files, compiled and printed `2154794671`. See the [guest A](benchmarks/checkout-a.json) and [guest B](benchmarks/checkout-b.json) trials.

Separate interleaved checks compared the two native builds directly. Each guest ran eight pairs with new caches and warm rechecks. The first sample suggested higher warm latency for the release. A second experiment ran 32 balanced, shuffled pairs on each guest using a dedicated prefetched cache per binary. Each warm sample made one origin GET and hit 14 cached objects. Every destination was freshly created, verified and compiled.

| Guest | Cold baseline / release | Warm baseline / release | Warm repeat baseline / release |
| --- | ---: | ---: | ---: |
| A | [56.9 / 56.0 ms](benchmarks/paired-a.json) | 44.0 / 53.8 ms | [63.9 / 66.5 ms](benchmarks/warm-a.json) |
| B | [57.7 / 56.0 ms](benchmarks/paired-b.json) | 46.0 / 50.5 ms | [59.2 / 57.6 ms](benchmarks/warm-b.json) |

The repeated results vary by guest and trial. They do not establish a consistent improvement in ordinary checkout. The large measured gains concern mounted workloads.

A separate local test on B published 512 MiB of deterministic input under a 256 MiB virtual address limit per CLI process. A 4 KiB change straddled the midpoint. The test checked sparse reads of both versions, verified the full history and compared the SHA-256 of a cold restore. Peak child RSS was about 42 MiB. The replacement wrote 2,393,510 bytes and read 534,852,624 origin bytes because it verified reused locators. Reducing this read cost for large edits remains open.

## Scope of the result

This lab exercised real Linux kernel mounts, local storage, Moto and a private disk-backed S3 service. It used generated fixtures and the project’s own source. It did not exercise an AWS bucket, a power cut, guest-disk loss, untrusted storage writers or continuous cross-machine coherence. Local syncs depend on the spool surviving. Some metadata operations after unlink can return `ESTALE`. The [roadmap](ROADMAP.md) lists the remaining production release gates.
