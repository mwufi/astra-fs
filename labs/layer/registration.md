# Pipelined layer registration

On a Mac, checking 4,096 files and opening the writer took **39.12 ms** with pipelined registration and **68.49 ms** with the original client. A single-file root showed no consistent change. This experiment measured startup through the adapter's constructor. The subsequent write and file sync still required a separate acknowledgement and stable barrier.

## What changes

Pass `--pipeline-stat` to the experimental [Linux layer mount](../../scripts/layer_mount.py) to send several ordinary STAT frames together during startup. The option works with the single writer, `--group-sync` and `--read-only`. Default registration and a one-file root still issue one request at a time. The new [client method](../../scripts/layer_client.py) `sizes(ids)` returns lengths in input order, including duplicates.

Each window fits within the platform's atomic pipe write bound in each direction, capped at 128 requests. This Mac fit 21. A 4,096-file inventory used 196 outgoing windows and still received 4,096 checked replies. The client validates IDs before sending, holds the pipe lock across the exchange and gives the entire exchange one 60-second I/O deadline. A timeout, truncated response, errno or invalid length terminates the child and discards all remaining replies. Exceptionally slow inventories may reach this limit. There is no retry on that session.

Each native STAT still pins the file identity for the session. The adapter compares every returned size with the initial directory scan. The immutable base must remain stable between enumeration and pinning. A replacement of the same length before the first STAT can escape that size comparison. The protocol, WAL, clean barrier checks, initial WAL and directory syncs and dirty file sync are unchanged.

## Mac measurements

[Raw samples](registration-mac.json) use nanoseconds. Times below are milliseconds. Original uses the unmodified scripts at `ed694db`. Scalar and pipeline use the new scripts with the option off and on. All three use the same Blood helper. A negative paired difference favors pipelining.

| Files | Median original | Median scalar | Median pipeline | p95 original | p95 pipeline | Median paired pipeline minus original | Pipeline lower |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 11.39 | 11.63 | 11.22 | 13.00 | 14.99 | −0.03 | 12/24 |
| 32 | 11.85 | 11.93 | 11.49 | 14.58 | 14.59 | −0.33 | 16/24 |
| 1,000 | 25.49 | 26.07 | 16.94 | 35.73 | 19.45 | −9.96 | 24/24 |
| 4,096 | 68.49 | 66.82 | 39.12 | 101.95 | 49.50 | −30.14 | 24/24 |

The [benchmark](bench_registration.py) used private synthetic roots on one arm64 Mac. Each arm started with an initialized empty WAL and marker, an equally sized editable file and a matching inventory of sparse files. Each cohort ran four shuffled sets of the six possible execution orders. One timed arm ran at a time. The startup clock includes the scan, fresh helper launch, log replay, writer startup syncs, size checks and adapter construction. The p95 is nearest-rank. Filesystem caches could be warm and the host had other activity.

Each registration checked names, lengths and timestamps. A subsequent single write of 4 or 16 KiB through the real callbacks measured the write acknowledgement and completion through file fsync. The benchmark checked WAL growth, read back the whole edited file and had an independent original client verify it while the writer was still open. All 288 cases passed. At 4,096 files, median write through fsync was 6.49 ms original and 6.58 ms pipelined. The result supports a startup improvement only. There was no kernel mount, remote storage or power loss in this run.

## Reproduce

Use a checkout containing this revision and the historical scripts at `ed694db`. Run from the repository root with Python 3.10+, a private writable temporary directory and a trusted ALOG/02 helper built as in [the lab guide](README.md). The checks below create only synthetic files and never mount a volume.

```sh
python3 -IB labs/layer/bench_registration.py --verify labs/layer/registration-mac.json
ASTRA_LAYER_BIN="$bin" python3 -IB tests/test_layer_pipeline.py
prior="$(mktemp -d)"
git archive ed694db1737c8ab44c381c2094034b47bf45ef2d \
  scripts/layer_client.py scripts/layer_mount.py | tar xf - -C "$prior"
python3 -IB labs/layer/bench_registration.py --bin "$bin" \
  --prior-scripts "$prior/scripts" --output "$prior/results.json"
```
