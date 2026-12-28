# Test the S3 gateway on one Linux host

[The regression](../tests/gateway_s3.py) publishes a 48 MiB synthetic asset with the [portable agent CLI](CLOUD-CLI.md), restarts the [gateway](GATEWAY.md) and reads one MiB near the end through a separate viewer credential. It measures both the viewer payload and the S3 reads needed to verify that payload. The storage service is a disposable [Moto server](https://docs.getmoto.org/en/latest/docs/server_mode.html) on loopback. The client, HTTP gateway, native Blood reader and writer, SQLite staging and S3 SDK run their usual code.

## Reproduce

Use an unprivileged Linux account, Python 3.11 or newer with SQLite and a [built Linux executable](../README.md#build-and-run) from the checkout. The following dependencies match the tested environment. Once installed, the test can run without external network access.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install 'boto3==1.45.8' 'moto[server]==5.2.7'
python3 tests/gateway_s3.py ./drift
```

The optional executable argument defaults to `DRIFT_BIN` or this checkout's `drift`. Keep the virtual environment active so the native SDK helper uses the same Python environment. The test clears inherited credentials, endpoints and proxies, directs the SDK to a private emulator, disables instance metadata and uses synthetic credentials. The agent receives a token file and the gateway URL. Both listeners bind to temporary ports on 127.0.0.1. No FUSE device, storage account or existing bucket is required.

Expect storage errors on stderr during the deliberate lost acknowledgment and corruption checks. A passing run exits zero and prints a single JSON record on stdout. The test fails on a wrong status, unexpected range, unrelated pack, payload mismatch, duplicate publication or partial corrupt response.

## What crossed the network

One run on unprivileged Linux x86-64 with Moto 5.2.7 and boto3 1.45.8 produced the following results. The fixture has three distinct 16 MiB packs and 384 individually identifiable verification frames. The read starts at byte 48,234,533, which is 37 bytes into a frame. It targets an earlier commit by ID even after a later publication.

| Path | Operations | Body bytes |
| --- | ---: | ---: |
| Gateway to viewer | One successful range after a metadata-only HEAD | 1,048,576 |
| S3 to gateway, last pack | Nine 128 KiB [GetObject ranges](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) | 1,179,648 |
| S3 to gateway, other packs | Zero | 0 |
| S3 to gateway, metadata | One commit read and one page read | 14,062 |
| Total from S3 | Eleven GETs | 1,193,710 |

The extra 145,134 bytes came from one additional verification frame's worth of data and the metadata. The native reader loads the immutable descriptor once. A repeated seek to the same pin required no additional metadata reads. Metadata size can vary with timestamps and compression. The test checks the keys, exact Range and Content-Range values, HTTP 206 responses and response lengths at the emulator. It compares every output byte against the source. These totals exclude headers, connection setup and the later fault tests.

## Failure and recovery checks

- A scoped worker creates `shots` and can write under `renders`. Creating another branch, writing to `renders-other` and publishing with a viewer token all return HTTP 403. The original `main` remains unchanged.
- The emulator accepts a branch update, then the test returns HTTP 503 to the caller in place of the successful response. The CLI recovers the original publication with exactly one branch PUT. After restarting the gateway with the same private state directory, replaying the original command returns the saved receipt without contacting S3 or resending file data.
- Two workers submit different children of the same base. A barrier holds both [conditional PUTs](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) until both present the same ETag. Moto evaluates them sequentially. One receives HTTP 200 and one receives HTTP 412. The winning CLI exits zero, the losing CLI exits 3, and only the winning path is added.
- The test changes a byte in the last requested frame of the private test object. A fresh reader reaches that frame but the gateway returns HTTP 502 and releases zero payload bytes. Restoring the original object lets a new `drift verify shots --history` verify all three reachable commits.

This is a reproducible transport and integrity test. A real movie can cross different chunk boundaries, require several seeks or involve unaligned metadata reads. The emulator cannot measure a provider's latency, IAM policy, costs or durability. Follow the [isolated real-bucket procedure](TEST-LAB.md#a-real-bucket-and-two-clients) before relying on a particular service.
