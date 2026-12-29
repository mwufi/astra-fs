# Native Blood access to the desktop R2 session

The desktop helper owns the configured SDK session and its download meter.
[The native transport](../mac/Local/r2_native.py) lets the Blood engine use
that helper's existing `S3Store`. The engine never needs an R2 access key,
session token, account endpoint or signed header.

## Gateway integration

Package `r2_native.py` and `r2_worker.py` alongside `r2.py`. Include the
matching [S3 bridge](../store/s3_bridge.py) and reference adapter. Create the
gateway with the native executable, then enter the transport before handling
requests or spawning native readers. Pass the actual configured store object.

```python
with astra_gateway.serve(args) as server:
    with r2_native.transport(server.origin.repo.io.store):
        local.serve(server, stopping)
```

Keep the gateway's existing access controls, port publication, meter and
shutdown handling around this serving loop. The desktop helper dedicates one
process to one workspace. The context replaces its process environment with
three paths for the lifetime of the native commands and restores it on exit.
It sets `DRIFT_S3_BRIDGE` to the private relay, `ASTRA_R2_SOCKET` to the
socket and `PATH` to a private launcher directory. The launcher uses the
helper's own Python executable with isolated mode, no site initialization
and no bytecode writes. Do not override the bridge after entering the context.

## Boundaries and failure behavior

- A fresh Unix socket with mode 0600 lives in a temporary 0700 directory.
  Treat processes running as the same local user as trusted. No TCP port or
  credential file is needed for this connection.
- The [worker](../mac/Local/r2_worker.py) presents the bucket and prefix from
  Blood's store argument. The helper compares them byte for byte with the
  active workspace. A mismatch closes the socket before any SDK call. Clients
  cannot select an endpoint or another store.
- The parent permits only canonical pack, page, commit and ref keys and their
  supported operations. The SDK adapter supplies the fixed bucket and prefix.
  It handles conditional PUTs, 429 backoff and ETag validation in one place.
  A lost response never causes the relay to retry a write.
- Concurrent workers can read a pinned revision while another publishes.
  Reads traverse the same metered SDK client as direct gateway reads. The
  relay forwards binary frames in bounded chunks and has no SDK or cache.
  Context exit closes idle connections, waits for handlers and removes the
  temporary directory.

## Offline checks

Use a matching native executable, Python 3.10+ and an isolated environment
containing boto3 and Moto's server dependencies. These tests use synthetic
credentials and loopback storage.

```sh
python3 -IB store/test_s3_bridge.py
DRIFT_TEST_MOTO=1 DRIFT_BIN="$PWD/drift" python3 -IB mac/Local/test_r2_native.py -v
```

The tests cover URI and key rejection, socket permissions, interrupted
requests, connection bursts, conditional errors, native publication, lost
acknowledgments, pinned reads and metered ranges. A corrupted second frame
must fail the entire read. The same pinned reader can then fetch a valid
copy. An SDK timeout instead ends that reader with no retry or partial reply.
See the [platform prerequisites](BLOOD-MAC.md) for other native commands.

## Pinned reader benchmark

Run the [offline benchmark](../mac/Local/bench_r2_native.py) with a release
binary. The second command increases the length of each reader session.

```sh
python3 -IB mac/Local/bench_r2_native.py ./drift --rounds 5 --scale 2
python3 -IB mac/Local/bench_r2_native.py ./drift --rounds 1 --scale 32 --readers 16
```

Each reader opens a pinned commit through the native `serve` protocol. A
read-only SDK substitute serves a 32 MiB fixture from memory. The benchmark
checks every byte and requires identical pack traffic across runs. It reports
median startup time, per-read latency percentiles and aggregate throughput.
Throughput includes verification and excludes startup and shutdown. The
numbers measure local transport, native verification and pipe overhead.
Actual R2 latency, transfer costs and gateway caching are outside this test.

The Apple Silicon host used an 8 KiB Unix socket send buffer. Each 128 KiB
frame needed sixteen payload reads in the worker. Requesting a 256 KiB send
buffer on the parent reduced this to two 64 KiB reads. The parent tolerates
lower kernel limits and leaves buffers of at least 128 KiB unchanged. The
listen backlog is 64 to accommodate simultaneous starts. The former backlog
refused a sixth connection when the accept loop was busy.

Five-round medians on macOS arm64 with Blood 0.0.25 and `--scale 2` follow.

| Workload | Original relay at `25aa1a1` | Tuned relay | Pack GETs |
| --- | ---: | ---: | ---: |
| 2,048 random 4 KiB reads, ops/s | 6,148 | 9,017 | 1,570 |
| 256 sequential 1 MiB reads, MiB/s | 437 | 582 | 2,048 |
| Four readers, 512 random 4 KiB reads each, ops/s | 13,048 | 20,754 | 1,607 |
