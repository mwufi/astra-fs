# Cost of a synchronous v1 overwrite through the desktop socket

A persistent Blood worker finished ahead of the ordinary CLI in **47 of 48 Mac groups** and **34 of 48 Linux groups**. On the Mac the mean interval from native dispatch to the first SDK call fell from 8.24 to 0.37 ms. Reusing the worker is worth a desktop experiment. The remaining 11 S3 calls accounted for 84% of the live Mac mean and 87% on Linux. Checking the receipt itself took under 0.1 ms on average.

This is a [single-writer lab](../../tests/bench_receipt_cost.py) on `ff9e87962c9db38f38cd71d777111244c8e62475`. All modes use the same loopback HTTP gateway, v1 native patch receipt, desktop Unix socket relay, boto3 clients and loopback Moto server. These are emulator timings. They exclude the Drive journal, FUSE, disk sync and WAN latency.

## Publication time

Each cell gives warm p50 / p95 in milliseconds for a synchronous `GET /head` followed by a `POST /patch` through receipt validation and client response decoding. Each run has 24 warm measurements per mode. The [four run summaries](receipt-ff9e879.jsonl) also include the first request in each mode, teardown, stage means and percentiles.

| Mode | Mac 1 | Mac 2 | Linux 1 | Linux 2 |
| --- | ---: | ---: | ---: | ---: |
| Normal CLI | 27.85 / 34.98 | 28.61 / 33.38 | 53.73 / 68.39 | 75.01 / 97.20 |
| Fresh lab worker per edit | 29.95 / 38.47 | 30.13 / 34.38 | 46.90 / 65.89 | 75.45 / 98.72 |
| One live lab worker | 17.58 / 23.30 | 17.27 / 21.24 | 51.16 / 61.01 | 59.42 / 89.61 |

The live worker saves a process launch and socket handshake per warm write. The fresh control retains the lab framing, manifest link and process shutdown. Linux varied substantially with shared host load. In an earlier interleaved trial before the connection count assertion, live won only 12 of 24 Linux groups and p95 rose from 72.58 to 78.21 ms. The experiment does not establish a reliable Linux tail improvement.

## Where time goes

Mean warm milliseconds over the two runs per platform. The rows above the total partition each request pair. SDK intervals include signing, HTTP, emulator work and reading the response. The first native interval includes dispatch, process startup when needed, socket setup and the first call into the relay. Gaps include Blood execution, transport and scheduling. The return interval includes the child reply and any per-write process exit. Live shutdown is reported separately.

| Stage | Mac CLI | Mac live | Linux CLI | Linux live |
| --- | ---: | ---: | ---: | ---: |
| Head SDK calls | 2.64 | 2.71 | 9.03 | 8.83 |
| Native dispatch to first SDK call | 8.24 | 0.37 | 2.29 | 0.29 |
| Patch SDK calls | 14.90 | 12.64 | 45.39 | 40.65 |
| Gaps between patch SDK calls | 1.06 | 0.84 | 3.41 | 3.37 |
| Last SDK return through native return | 0.43 | 0.16 | 1.38 | 0.47 |
| Gateway publication outside native call | 0.73 | 0.59 | 0.72 | 0.70 |
| Gateway receipt check | 0.026 | 0.021 | 0.056 | 0.061 |
| Remaining HTTP, auth and client work | 0.93 | 0.94 | 2.23 | 2.38 |
| **Total** | **28.95** | **18.27** | **64.50** | **56.76** |

The SDK times changed too, so the full difference cannot be attributed to launch. Every timed edit issued seven GETs and four PUTs, ending with one conditional ref PUT. Head loads the ref and commit. Blood checks the ref, loads the commit and page, reads one 128 KiB pack range and writes the 4 KiB replacement pack, page and commit. The relay rereads the ref for its ETag before the conditional PUT. That last GET alone averaged 1.23 ms on Mac and 4.49 ms on Linux with the live worker.

A next experiment could retain the ETag from the native writer's own initial ref GET for just that request. Bind it to the exact store, key and expected pin, consume it once and keep the final If-Match. Test peer updates between GET and PUT, lost responses and session reuse before adopting it. This benchmark keeps both ref reads.

## Controls and limits

Each run seeds a 64 MiB synthetic image. After one write in each mode, four blocks rotate through all six orders of the three modes. A group compares consecutive edits on the same branch at distinct, evenly spaced 4 KiB offsets. The pinned parent changes on every edit. Separate CLI and worker processes therefore advance the branch between live requests. The harness checks 51 socket connections for 75 edits, the exact SDK sequence, HTTP storage events, pack byte counters, every commit's parent, receipt and patched bytes, the final image and the unchanged seed. An untimed stale write must conflict without any PUT.

The prototype adapts a copy of [the framed worker](../../labs/patch_worker.blood) for a fixed store, branch, path and message. It links the gateway's private manifest for one synchronous request and passes only the private socket setting to the worker. No production entry point changes. A separate Linux probe discarded a complete worker reply after CAS. The gateway returned 502 with one ref PUT, rejected the stale retry, then accepted an edit based on the recovered pin. Actual worker death, multiplexing, cancellation and long-lived resource use still need testing.

## Reproduce

Use Blood 0.0.25, Python 3.12 and the [Moto dependencies](../GATEWAY-S3.md). The reported versions were boto3 1.45.8 and Moto 5.2.7. Run from a checkout containing this script. Use a short private temporary path outside the checkout for the compiler cache and Unix socket.

```sh
set -eu
umask 077
lab=$(mktemp -d "${TMPDIR:-/tmp}/receipt.XXXXXXXX")
trap 'rm -r "$lab"' EXIT
mkdir "$lab/src" "$lab/tmp" "$lab/home" "$lab/cache"
export TMPDIR="$lab/tmp" BLOOD_HOME="$lab/home" BLOOD_CACHE_DIR="$lab/cache"
export BLOOD_TOOLCHAIN=local BLOOD_CPU=generic BLOOD_DAEMON=0
git archive ff9e879 -- '*.blood' | tar -xf - -C "$lab/src"
(cd "$lab/src" && blood check && blood build --release -o "$lab/drift")
python3 -IB tests/bench_receipt_cost.py --prepare-lab "$lab/src/receipt"
(cd "$lab/src" && blood check && blood build --release drift.receipt.main -o "$lab/worker")
for run in 1 2; do
    nice -n 10 python3 -IB tests/bench_receipt_cost.py --bin "$lab/drift" \
        --lab "$lab/worker" --interleave --writes 75
done
```

Omit `--lab` and `--interleave` for the ordinary CLI alone. Supply just `--lab PATH` for a persistent worker or add `--fresh` to start it on every write. Run each trial in a fresh Python process so Moto has a new bucket.
