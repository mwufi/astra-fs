# Keeping one Blood patch process alive

A live worker beat a fresh CLI on 266 of 384 paired writes on the Mac
and 228 of 384 on Linux. Its median was lower in both passes on both
machines. Its p99 was worse on both machines in the first pass and better
in the repeat. These results support further testing behind the gateway.
They do not establish a tail-latency improvement.

This opt-in [worker](../labs/patch_worker.blood) reuses one local
`drift.Session` across a sequence of requests. It calls the same
`Session.patch_file` as the CLI, including a fresh branch lookup, verified
reads, immutable writes, file and directory syncs and the conditional branch
advance. Every 4 KiB write publishes its own revision. The CLI has no new
commands. The release CLI binaries were byte-identical with and without the
worker source on both tested hosts.

## What was timed

The [driver](../tests/bench_patch_worker.py) uses the first 32 scattered
4 KiB writes of the [LSVD trace](../scripts/lsvd_lab/workload.py) for seeds
4531–4536. Each seed starts three independent local stores from the same
64 MiB high-entropy image. It rotates all six orders across matching writes
and waits for each publication before starting the next.

* **CLI** starts the normal `drift patch` process for every edit.
* **New** starts a worker, exchanges one request and closes it for every edit.
* **Live** starts a worker on the first edit, reuses it for all 32 and closes
  it on the last edit. The first and last samples pay those costs.

Timing starts after writing the same manifest in each private directory
and includes spawning when needed, request and response transport, parsing
the resulting pin and waiting for process exit when applicable. The driver
compares pack I/O for every matched edit. Outside the timer it checks each
head, runs `verify --history` and compares both full images with the expected
bytes. Cold means a fresh process. OS caches stay enabled. There is no Astra
object cache, FUSE mount, gateway, network or guest-wide disk barrier here.

## Publication latency

Each row summarizes 192 calls in milliseconds. The p99 is the second
slowest sample. Wins count matched edits where Live finished sooner than
the named control. The two passes used the same seeds on shared hosts
(macOS 27.3.1 on an M4 Pro and an x86-64 Linux VM). The repeat also checked
corrupt input and exact history length and restricted the child environment.

| Host and pass | Mode | Median | p95 | p99 | Maximum | Mean | Live faster |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mac 1 | CLI | 93.73 | 212.22 | 965.40 | 1299.58 | 116.42 | 140/192 |
| Mac 1 | New | 89.32 | 193.78 | 342.65 | 407.99 | 100.74 | 118/192 |
| Mac 1 | Live | 80.85 | 218.77 | 1181.14 | 1191.72 | 109.39 | — |
| Mac 2 | CLI | 83.81 | 181.06 | 330.25 | 358.00 | 93.75 | 126/192 |
| Mac 2 | New | 79.73 | 177.78 | 447.82 | 585.71 | 94.60 | 126/192 |
| Mac 2 | Live | 73.08 | 159.79 | 229.95 | 753.50 | 83.54 | — |
| Linux 1 | CLI | 30.15 | 65.29 | 87.19 | 90.91 | 32.13 | 105/192 |
| Linux 1 | New | 27.23 | 61.28 | 95.64 | 118.45 | 31.45 | 105/192 |
| Linux 1 | Live | 28.67 | 53.90 | 95.04 | 234.35 | 30.10 | — |
| Linux 2 | CLI | 31.08 | 70.82 | 81.93 | 89.06 | 35.02 | 123/192 |
| Linux 2 | New | 29.34 | 74.15 | 94.30 | 94.69 | 34.63 | 119/192 |
| Linux 2 | Live | 28.76 | 67.62 | 79.37 | 84.72 | 32.31 | — |

## Cold and warm calls

Medians in milliseconds use nearest rank throughout. A separate read-only
control asks for the same current branch head 192 times per mode. This
measures the combined cost of process startup, exit, lookup and transport.
First measures the first publication in each of six rounds. Steady covers
the middle 30 calls per round, excluding worker startup and shutdown.
The publication table above includes both.

| Host and pass | Head CLI | Head New | Head Live | First CLI | First Live | Steady CLI | Steady Live |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mac 1 | 7.160 | 6.918 | 0.046 | 94.90 | 75.32 | 92.63 | 80.10 |
| Mac 2 | 6.895 | 6.806 | 0.049 | 79.18 | 70.07 | 84.09 | 73.48 |
| Linux 1 | 2.567 | 3.152 | 0.089 | 24.86 | 43.27 | 30.11 | 28.67 |
| Linux 2 | 2.414 | 3.114 | 0.089 | 38.22 | 40.14 | 31.08 | 28.55 |

Reusing a process eliminated most of the lookup time. Durable publications
still spent tens of milliseconds per write. The slowest call with a live
worker took 754 ms in the Mac repeat, despite the improved p99. The runs
used shared storage, so differences between modes can include unrelated
disk and scheduling stalls.

## Failure and freshness checks

The protocol accepts only a private working directory, a fixed local
`store`, branch `main`, file `image` and manifest `manifest`. The driver owns
the directory and waits for the reply before changing the manifest. Requests
are exactly 68 bytes, either `P1 ` plus a lowercase 64-byte base ID and LF,
or `H1 ` plus 64 zeroes and LF. Replies have a little-endian u64 byte count
and a payload of at most 512 bytes. The client bounds reads and waits.

* Coalesced frames returned separate replies. Truncated frames, invalid
  opcodes, invalid IDs, non-UTF-8 input and bad terminators closed the
  session without processing a following request.
* A symlink or oversized manifest ended the session. A malformed manifest
  and a damaged parent pack returned `INVALID`. The head stayed unchanged.
* The worker observed an external CLI publication and rejected the stale
  base with `CONFLICT`. A fresh CLI read saw the worker's own update while
  an already-open `drift serve` reader stayed on its original pin.
* Closing the reply pipe before a valid write produced exit code 1 **after
  the branch advanced**. A restarted worker rejected a replay against the
  old base. A caller that lost the reply must reconcile the head.

## Before production

Keep one outstanding request per worker and isolate stores and authorization
contexts. Replace the shared manifest name with a request-owned descriptor
or bounded immutable bytes. Define deadlines, shutdown, crash recovery,
backpressure and a way to recognize a previously committed request even
after another writer advances the branch. Test concurrent writers, disk
exhaustion, long-running memory use and the full mounted publication path
before deciding whether process reuse is worth the extra state.

## Reproduce

Use Blood 0.0.25 and Python 3.10+ on Unix. This lab was based on the
`54f042e` engine. Pass `--rounds 0` for just the protocol and recovery tests.

```sh
set -eu
umask 077
lab=$(mktemp -d "${TMPDIR:-/tmp}/astra-worker.XXXXXXXX")
trap 'rm -r -- "$lab"' EXIT
mkdir -p "$lab/src/labs" "$lab/tmp"
export TMPDIR="$lab/tmp/" BLOOD_HOME="$lab/home" BLOOD_CACHE_DIR="$lab/cache"
export BLOOD_CPU=generic BLOOD_DAEMON=0 BLOOD_TOOLCHAIN=local
git archive 54f042e -- '*.blood' | tar -xf - -C "$lab/src"
cp labs/patch_worker.blood "$lab/src/labs/"
(
    cd "$lab/src"
    blood check
    blood test --release --engine native
    blood build --release -o drift
    blood build --release drift.worker.main -o worker
)
python3 -IB tests/bench_patch_worker.py "$lab/src/drift" "$lab/src/worker"
```

## Desktop socket qualification

The [receipt lab](../tests/bench_receipt_cost.py) adapts a disposable copy
of the Blood worker for one synthetic S3 store and one private desktop
socket. Only a receipted `PATCH/1` for `main`, `image` and message
`snapshot` qualifies. Other requests, including `PATCH/2`, select the
ordinary CLI before handoff. The packaged app has no worker switch.

The seven original probes at `a7a7a90` passed
by reproducing two faults on Mac. A concurrent link to the same manifest
returned HTTP 502 with `FileExistsError` in the gateway log. Killing the
child before sending a frame disconnected HTTP. Killing it after CAS
returned 502. In both death cases the next write reused the broken pipe
and shutdown raised `child failed`.

All ten [updated probes](../mac/Local/test_r2_worker.py) passed in three
consecutive runs on the same fixture.

* One writer owns the manifest from link through reply or retirement.
  The gateway admits two PATCH requests. A second writer waits up to two
  seconds, then gets HTTP 503 with `Retry-After: 1` before handoff. If the
  first finishes in time, the waiting stale base gets 409. The two edits
  together write one pack, page, commit and conditional ref.
* Eight consecutive pairs of HTTP handlers stage distinct edits before
  contending for one slot. All 16 frames use the same child. Each pair
  produces one verified receipt, one 409 and one conditional publication.
  Every payload changes the file. An identical overwrite can skip the pack PUT.
* The driver allows four seconds each for the reply length and body.
  A broken pipe, EOF, stalled CAS acknowledgment or dropped reply retires
  the child and returns HTTP 502 with an explicit uncertain outcome.
  There is no replay or CLI fallback. Death before the frame wrote nothing.
  Each post-CAS fault left one successful conditional ref PUT. After
  checking the saved pin, parent and bytes, an independent edit used a
  replacement child in the same slot. A stale request then made only GETs.
* Two independent workers or a worker and CLI can still race on the same
  ETag. With Moto's conditional PUT evaluation serialized, the ref PUTs
  returned 200 and 412. The losing client saw a conflict.

A lost reply can hide a completed publish. Check branch history before
retrying, especially if a peer has since advanced the head. These probes
cover a single fixture and process. They do not establish recovery across
gateway restarts or cancellation of an in-flight storage call.

### Same-socket timing on Mac

Each row is a separate run with one socket shared by all three modes.
Cells show warm p50 / p95 in milliseconds, 24 samples per mode. The
control was the 0.7.1 release CLI (`22be804`). The worker used the
`a7a7a90` Blood sources in every run. Compare modes within a row.

| Driver | Release CLI | Fresh worker | Live worker |
| --- | ---: | ---: | ---: |
| Original `a7a7a90` | 29.74 / 32.41 | 30.32 / 37.19 | 17.96 / 21.05 |
| Serialized, run 1 | 29.24 / 43.60 | 30.75 / 41.15 | 16.74 / 36.34 |
| Serialized, run 2 | 27.42 / 31.51 | 27.99 / 32.25 | 15.16 / 19.46 |

The live worker finished ahead of the release CLI in all 48 warm groups
with serialization. Tail times varied. The timer spans `GET /head` and
`POST /patch` through receipt decoding for a 4 KiB overwrite of a 64 MiB
image. The [interleaved workload](benchmarks/receipt-ff9e879.md) rotates
all six orders. Each run checked 51 native socket connections for 75
writes, seven GETs and four PUTs per write ending in conditional ref PUT,
receipts, lineage, final bytes and stale rejection. This measures loopback
Moto. It excludes real R2, the Drive journal, FUSE and disk sync.

### Reproduce the socket checks

Use a short private scratch path, Blood 0.0.25, boto3 1.45.8, Moto 5.2.7
with server support and an absolute `DRIFT_BIN` path to the 0.7.1 CLI.
Run from the repository root. The archived suite asserts the original
failures. The current suite asserts recovery. If building inside a short
checkout, use a private directory under the checkout for `lab` and run
`git -C "$lab/src" init -q` before `blood check` to separate the temporary
source root from its sibling compiler cache.

```sh
set -eu
umask 077
export DRIFT_BIN
test -x "$DRIFT_BIN"
lab=$(mktemp -d /tmp/receipt.XXXXXXXX)
trap 'rm -r -- "$lab"' EXIT
mkdir "$lab/src" "$lab/tmp" "$lab/original"
export TMPDIR="$lab/tmp" BLOOD_HOME="$lab/home" BLOOD_CACHE_DIR="$lab/cache"
export BLOOD_CPU=generic BLOOD_TOOLCHAIN=local BLOOD_DAEMON=0
git archive a7a7a90 | tar -xf - -C "$lab/original"
git archive a7a7a90 -- '*.blood' | tar -xf - -C "$lab/src"
python3 -IB tests/bench_receipt_cost.py --prepare-lab "$lab/src/qualification"
(cd "$lab/src" && blood check && blood build --release drift.receipt.main -o "$lab/worker")
export DRIFT_TEST_MOTO=1 DRIFT_TEST_R2_WORKER="$lab/worker"
for tree in "$lab/original" "$PWD"; do
    (cd "$tree" && python3 -IB mac/Local/test_r2_worker.py)
done
for tree in "$lab/original" "$PWD" "$PWD"; do
    (cd "$tree" && nice -n 10 python3 -IB tests/bench_receipt_cost.py \
        --bin "$DRIFT_BIN" --lab "$lab/worker" --interleave --writes 75)
done
```

To rerun an existing socket worker, set `DRIFT_BIN` and
`DRIFT_TEST_R2_WORKER` to absolute executable paths. The worker must be
the `drift.receipt.main` build above. The standalone local-store worker
uses a different adapter. These checks also run the normal native socket
and HTTP receipt paths with worker selection removed.

```sh
set -eu
export DRIFT_BIN DRIFT_TEST_R2_WORKER DRIFT_TEST_MOTO=1
test -x "$DRIFT_BIN"
test -x "$DRIFT_TEST_R2_WORKER"
python3 -IB mac/Local/test_r2_worker.py
unset DRIFT_TEST_R2_WORKER
python3 -IB mac/Local/test_r2_native.py
python3 -IB tests/test_patch_receipt.py
```
