# Pinned reads of 1,026 small files

On the [synthetic monorepo](../../scripts/labs_monorepo.py), one explicit
`serve --batch-small` request reduced median end-to-end time from **21.856 ms
to 10.030 ms** compared with individual pipe requests using `--prefetch-packs`.
Both fetched one pack and five metadata objects. Batching saved 1,025 pipe
round trips. The [harness](../../tests/bench_reader_small.py) checked every
path and byte in each trial.

| Local mode | Open ms | Read or checkout ms | Total ms | Blood CPU ms | Client CPU ms | GETs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Snapshot, default | 7.995 | 39.918 | 49.641 | 31.473 | 16.226 | 1,000 |
| Snapshot, pack prefetch | 8.032 | 13.965 | 23.361 | 7.787 | 14.811 | 6 |
| Direct pipe, pack prefetch | 8.086 | 12.105 | 21.856 | 8.114 | 12.656 | 6 |
| Direct pipe, small-file batch | 8.110 | 0.597 | 10.030 | 3.654 | 4.999 | 6 |
| Native checkout to a fresh directory | — | 316.229 | 316.229 | 283.870 | 1.863 | 6 |

Eight alternating-order trials per mode used a single local pin, 41,255
logical file bytes and fresh readers. Astra disk caching was disabled and
the operating system caches stayed enabled.
All modes read 92,655 storage bytes including metadata in this run. Generated
timestamps can change compressed metadata sizes. Open includes decoding the
index. Total includes process teardown. CPU uses user and system time from
`getrusage` for the child and Python client. Columns show separate medians.
Checkout also creates files and restores metadata. Validation and cleanup ran
outside the timed sections. These timings cover a local single-pack scan.
They exclude gateway, mount and network costs.

The batch carries up to 2,048 distinct, nonempty single-chunk files of at
most 16 KiB each, with 1 MiB total and 64 contiguous storage ranges. The
[offline socket test](../../tests/test_reader_small_socket.py) moved the
branch after startup, then read rows 4, 1, 0 and 130 from the original pin.
Moto observed exactly `bytes=0-1`, `bytes=4-4` and `bytes=130-130`. A request
for 65 disjoint bytes issued zero SDK calls. A subsequent single read worked.

## Reproduce

Measured commit `ef0f5e99618638b79d25ded95f6535a59259a90c` on macOS 27.3.1
arm64, Python 3.12.8 and Blood 0.0.25 (store vintage `e480e909`).
The release binary had SHA-256
`361e61237bd17a29798dcc076f512a14ec7cefa09664833a0e0da1eb52c39aa0`.
The optional isolated socket test used Moto 5.2.7 and boto3 1.45.8 with real
HTTP disabled.

```sh
work=$(mktemp -d)
export BLOOD_HOME="$work/home" BLOOD_CACHE_DIR="$work/cache"
export BLOOD_DAEMON=0 BLOOD_CPU=generic BLOOD_TOOLCHAIN=local DRIFT_BIN="$work/drift"
blood build --release --target macos-arm64 -o "$DRIFT_BIN"
python3 -IB tests/bench_reader_small.py --rounds 8
python3 -IB tests/test_reader_small.py
python3 -IB tests/test_stream.py
DRIFT_TEST_MOTO=1 python3 -IB tests/test_reader_small_socket.py
```
