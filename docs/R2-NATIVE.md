# Direct Blood access to a scoped R2 session

The [Mac workspace](../mac/Local/r2.py) and the
[cloud grant runner](../scripts/astra_r2.py) own their configured S3 SDK
sessions. The [Blood engine](../store/s3_socket.blood) opens a private Unix
socket to the helper and uses its existing `S3Store`. Only the helper knows
the access key, session token, account endpoint and signed headers.

## Packaging and integration

Build the matching Blood executable from the tracked Blood sources, including
`store/s3_socket.blood` and `store/s3_uploads.blood`. Package `r2_native.py` with
the helper, the [S3 bridge](../store/s3_bridge.py), SDK and reference adapter. The helper
uses the bridge's in-process request handler. The native path uses no
`r2_worker.py` process or Python launcher. Update the executable and helper
together. An older engine that requires an SDK worker cannot use this socket.

After creating the store, enter [the transport](../mac/Local/r2_native.py)
before starting native commands. Stop reader sessions before closing the
transport. For a gateway that owns the reader sessions, exit the gateway first.

```python
with contextlib.ExitStack() as relay, astra_gateway.serve(args) as server:
    if args.bin:
        relay.enter_context(r2_native.transport(server.origin.repo.io.store))
    local.serve(server, stopping)
```

Each helper process serves one workspace. The context replaces its environment
with `ASTRA_R2_SOCKET` and a `PATH` containing only the private directory.
Launch Blood by absolute path. Exiting restores the original environment.

The [standalone CLI](../store/store.blood) continues to use an absolute
`DRIFT_S3_BRIDGE` path and its normal SDK worker when `ASTRA_R2_SOCKET` is
absent. If the socket variable is present, an invalid path, failed connection
or workspace mismatch ends the command. Blood never falls back to ambient
credentials. Directory stores use the local filesystem as before.

## Boundaries and failure behavior

- A fresh Unix socket with mode 0600 lives in a temporary 0700 directory.
  Treat processes running as the same local user as trusted. No TCP port,
  credential file or script is created for this transport.
- Blood sends the validated `s3://bucket/prefix` URI followed by a newline.
  The helper checks the exact workspace before returning `+`. Clients cannot
  choose an account, another prefix or a different endpoint.
- Each connection carries one request at a time. Blood
  validates the five-byte status and length header before allocating the
  response body. Partial frames, unexpected statuses and invalid lengths fail.
- The helper admits canonical pack, page, commit and ref operations. Its SDK
  adapter handles conditional PUTs, 429 backoff and ETag validation. A lost
  response never causes the transport to replay a write. Reconcile the ref
  and candidate commit before retrying an ambiguous update.
- Blood suppresses `SIGPIPE` only while sending a socket request. If the
  helper disconnects, the command can still report the transport failure and
  preserve the reconciliation instructions for a conditional write.
- Concurrent readers and publishers share the metered SDK session. A bad
  frame digest fails the whole read. A later read can recover on the same
  pin. Transport failures end the reader and the gateway adapter reaps it.
  Context exit closes idle sockets, joins handlers and removes the directory.

## Offline checks

Use Blood 0.0.25, Python 3.10+ and an isolated environment with boto3 and
Moto's server dependencies. Keep its `python3` first on PATH for the
standalone worker tests. Use the [Mac build environment](BLOOD-MAC.md) on
Apple Silicon. The tests use synthetic credentials and loopback storage.

```sh
blood check
blood test --release --engine native
blood build --release -o drift
export DRIFT_TEST_MOTO=1 DRIFT_BIN="$PWD/drift"
python3 -IB mac/Local/test_r2_native.py -v
python3 -IB mac/Local/test_r2_upload.py -v
python3 -IB tests/test_r2_agent.py Input.test_direct_cross_process_publication
python3 -IB tests/test_stream.py
python3 -IB store/test_s3_bridge.py
python3 -IB store/s3_test.py ./drift
python3 -IB tests/s3_faults.py ./drift
```

The direct tests run with no worker on PATH. They also verify that a working
standalone worker stays unused when the selected socket is unavailable.
For a full Mac packaging check, supply a local wheel directory matching
`mac/Local/r2-requirements.txt` through `ASTRA_R2_WHEELS`, then run
`ASTRA_TEST_BLOOD="$DRIFT_BIN" python3 -IB mac/Local/test_r2.py`.

## Opt-in pack uploads

The desktop and grant runner still use one socket. For a dedicated upload
command the helper may explicitly request `r2_native.transport(store, pack_puts=4)`.
Supported values are integers from 1 to 4. The context discards ambient
`ASTRA_R2_PACK_PUTS` settings and passes a validated override only to its
children. The setting has no effect on directory stores or standalone SDK
workers. Start a new default context for read-only commands.

[Blood](../store/s3_uploads.blood) opens the requested number of sockets per
client. Only nonempty, canonical packs up to 16 MiB with a matching SHA-256
can overlap. Each socket holds at most one pending PUT. Blood sends the bytes
before returning to the packer and waits for the oldest reply before reusing
a socket. Four sockets allow at most 64 MiB of in-flight pack payload per
client. SDK buffers and process memory are additional. Concurrent commands
each have their own limit.

A queued pack PUT means submitted. Blood checks all outstanding replies
before any read, page, commit or ref update. A failed pack blocks further
requests on that client. The existing SDK adapter verifies duplicate bytes
after a 412 and retries explicit throttling with the same bytes. Cancellation
can leave unreferenced immutable packs. It never triggers a cleanup write.
If the final conditional ref PUT has already reached storage, a lost reply
requires reconciliation.

The [failure tests](../mac/Local/test_r2_upload.py) observed no metadata or
ref PUT after a rejected pack, mismatched duplicate, lost pack acknowledgment
or cancellation during four active uploads. A competing ref update won.
Dropping a successful final ref reply resulted in a single ref PUT and an
error instructing the caller to check the branch. The loopback Moto test
also requires four simultaneous HTTP pack requests.

### Offline measurements

The [benchmark](../mac/Local/bench_r2_upload.py) imports distinct 4 MiB files
into a disk-backed synthetic SDK with 1.1 seconds of added delay per pack.
It checks the write order and final ETag condition, then checks out the pin
with a new process and no native cache and compares every byte. Times cover
only the import. Peak RSS in MiB is recorded separately for the Python
harness and native child before checkout. These are single local trials
without network bandwidth limits, live throttling or real SDK memory costs.

```sh
for count in 1 2 4; do
    python3 -IB mac/Local/bench_r2_upload.py ./drift --packs 16 --delay-ms 1100 --pack-puts "$count"
done
# Allow about 6 GiB of scratch space for source, storage and checkout.
python3 -IB mac/Local/bench_r2_upload.py ./drift --packs 512 --delay-ms 1100 --pack-puts 4
```

| Host | MiB verified | Peak pack PUTs | Seconds | MiB/s | Helper RSS | Blood RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Apple Silicon | 64 | 1 | 18.461 | 3.47 | 63.9 | 18.5 |
| Apple Silicon | 64 | 2 | 8.949 | 7.15 | 70.7 | 17.5 |
| Apple Silicon | 64 | 4 | 4.520 | 14.16 | 83.4 | 17.5 |
| Apple Silicon | 2,048 | 4 | 142.797 | 14.34 | 164.2 | 24.2 |
| Linux | 64 | 1 | 19.231 | 3.33 | 29.5 | 25.5 |
| Linux | 64 | 2 | 9.173 | 6.98 | 33.3 | 25.3 |
| Linux | 64 | 4 | 4.718 | 13.56 | 41.5 | 25.5 |
| Linux | 2,048 | 4 | 144.010 | 14.22 | 41.5 | 25.5 |

Overlap helps most when the upload latency dominates. With no added delay
on Apple Silicon, three 128 MiB trials per setting gave median throughput
of 294 MiB/s serially and 339 MiB/s with four sockets. The faster setting
reached only one to three simultaneous PUTs in these trials.

## Pinned reader benchmark

```sh
python3 -IB mac/Local/bench_r2_native.py ./drift --rounds 8 --scale 2
python3 -IB mac/Local/bench_r2_native.py ./drift --rounds 1 --scale 32 --readers 16
```

The [benchmark](../mac/Local/bench_r2_native.py) opens pinned commits through
the native `serve` protocol against a 32 MiB fixture in memory. It checks every
byte and requires identical pack traffic across runs. Throughput includes
verification and excludes startup and shutdown. The measurements cover local
transport, native verification and pipe overhead. R2 latency, transfer costs
and gateway caching are outside this test.

The table shows medians from eight runs per engine on Apple Silicon with
Blood 0.0.25 release builds and `--scale 2`. Each run used the corresponding
helper and alternated which engine ran first. The prior engine at `6566ee5`
used the tuned Python relay. Both versions made the same pack GETs.

| Workload | Prior relay | Direct socket | Pack GETs |
| --- | ---: | ---: | ---: |
| 2,048 random 4 KiB reads, ops/s | 9,957 | 13,268 | 1,570 |
| 256 sequential 1 MiB reads, MiB/s | 679 | 831 | 2,048 |
| Four readers, 512 random 4 KiB reads each, ops/s | 20,867 | 22,816 | 1,607 |

The longer direct run verified 32,768 random reads, a 4 GiB sequential scan
and 131,072 random reads across 16 simultaneous sessions. The parent requests
a 256 KiB send buffer on systems with defaults below 128 KiB, tolerates lower
kernel limits and allows 64 pending connections during bursts of reader starts.
