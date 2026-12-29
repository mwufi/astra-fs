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
requests, concurrent binary frames, conditional errors, native publication,
pinned reads and metered ranges. They exercise the transport directly.
The native `apply` and `verify-folder` commands in base revision `5fcd630`
use Linux procfs paths and failed separately on Apple Silicon. Verify the
[platform prerequisites](BLOOD-MAC.md) before enabling those operations.
