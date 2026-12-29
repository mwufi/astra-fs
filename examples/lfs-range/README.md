# Read a pinned Git LFS range

An agent holding a small pointer file can read a byte range from a local Astra
store or an already authorized S3 workspace without Git, a smudge filter or a
full checkout. Use Python 3.10+ on POSIX, this source checkout and a trusted
Blood `drift` binary.

## Local store

```sh
export DRIFT_BIN=/absolute/path/to/drift
export ASTRA_LFS_STORE=/absolute/path/to/local/store
pin=$("$DRIFT_BIN" --store "$ASTRA_LFS_STORE" head main)
python3 -IB examples/lfs-range/read.py asset.pointer --commit "$pin" \
    --offset 131068 --length 9 -o probe.bin
```

Capture and approve the full lowercase Astra commit ID once and reuse it across
reads. A moving branch name is rejected. Explicit `--bin` and `--store` override
the environment. Keep the executable, store and destination directory under
trusted control.

## Private S3 session

Run the reader as a child of a trusted helper that already holds an
[Astra workspace session](../../docs/R2-NATIVE.md). The helper supplies the
absolute `ASTRA_R2_SOCKET` path and the exact `s3://bucket/prefix` through
`ASTRA_LFS_STORE` or `--store`. It must stay alive through publication of the
output. For example, a Python host that already has a configured `S3Store`
can run the following inside its existing `r2_native.transport(store)` context.

```python
import os
import subprocess
import sys

subprocess.run(
    [sys.executable, "-IB", "examples/lfs-range/read.py", "asset.pointer",
     "--bin", drift_binary, "--commit", approved_commit,
     "--offset", "131068", "--length", "9", "-o", "probe.bin"],
    env={"ASTRA_LFS_STORE": f"s3://{store.bucket}/{store.prefix}",
         "ASTRA_R2_SOCKET": os.environ["ASTRA_R2_SOCKET"]},
    stdin=subprocess.DEVNULL, check=True,
)
```

Use an absolute `drift_binary` with socket support. The socket and its parent
directory must belong to the current user and have modes 0600 and 0700
respectively. Keep the socket private and treat other processes running as the
same user as trusted. The reader issues only pinned reads. The helper controls
the session's permissions and checks the exact URI on each connection.

The CLI has no credential options. It ignores ambient AWS configuration,
endpoint overrides, SDK bridges and caches. A missing or expired session,
wrong prefix or rejected request fails without provider fallback. Never put
keys, tokens, signed URLs or connection details in a pointer file.

## Pointer and output

The input must be one regular file containing exactly the following three ASCII
lines, with LF endings including the final LF. This example uses the synthetic
fixture's OID. Extensions, duplicate fields, other hash algorithms, leading zeros
and empty objects are outside this example.

```text
version https://git-lfs.github.com/spec/v1
oid sha256:c0050d3a0c63aaa897d5567203cdaf631ac6af78a10f48a0d0e683ee6800c76d
size 16777216
```

For OID `h`, the only accepted path is `lfs/{h[:2]}/{h[2:4]}/{h}`. Blood must
report a regular file of the declared size. Supply an absolute, zero-based
byte offset and a positive length contained in that file. The destination
must be a new file outside the store in an existing directory. The CLI
stages privately and links the completed bytes into place without replacing
an existing entry, including a concurrent creation. The destination filesystem
must support hard links. On success stdout contains a JSON receipt.

## What is verified

* Blood validates the pinned metadata and the covering chunks or frames.
  Untouched regions can still be missing or damaged. The receipt includes
  `range_sha256`. Use `--range-sha256 HEX` to require a digest obtained
  independently for this exact offset and length.
* Trust the importer and the selected commit to map the LFS OID to the
  correct bytes. For a one-chunk object the native chunk digest must also
  match the OID. For a multi-chunk object a wrong file of the same size
  could occupy that path in a valid Astra commit. A partial read alone
  cannot prove the complete Git LFS SHA-256.
* Request offset zero and the full pointer size to hash every byte against
  the OID. Only this case returns `full_oid_verified: true`. A mismatched
  full digest, wrong range digest, short read or native failure discards
  the staged output.

## Offline measurement

```sh
DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/test_lfs_range.py --report
DRIFT_TEST_MOTO=1 DRIFT_BIN=/absolute/path/to/drift python3 -IB tests/test_lfs_range_socket.py
```

The socket test uses Moto and boto3 in process with real HTTP disabled. It
publishes a synthetic 1 MiB file with `lfs-put`, advances the branch and reads
nine bytes across a frame boundary at the original pin. It checks the receipt
against four metadata GETs and two 128 KiB S3 range GETs. Failure cases cover
an invalid workspace, expired session and denial during the second frame.

The local test generates a 16 MiB SHAKE-256 fixture from `driftfs chunk test v1`,
uses ordinary `drift push`, advances `main` and checks reads against the
original pin. The table shows logical storage reads measured with native
Astra FS 0.7.0 (`8b54e79`) on macOS ARM, without a disk cache.

| Offset | Bytes requested | Metadata bytes | Pack bytes | Total bytes | Total GETs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 4,096 | 10,846 | 131,072 | 141,918 | 5 |
| 131,068 | 9 | 10,846 | 262,144 | 272,990 | 6 |
| 1,163,926 | 5 | 10,846 | 246,424 | 257,270 | 6 |
| 16,777,215 | 1 | 10,846 | 120,668 | 131,514 | 5 |
| 0 | 16,777,216 | 10,846 | 16,777,216 | 16,788,062 | 11 |

Each call runs native `stat` and `cat` on the same pin and exact path. Each
loads the same commit and one metadata page. The receipt counts both reads,
subtracts one `stat` cost from the `cat` counters to isolate packs, and sums
both native reports for the total. Tests independently check stored metadata
lengths and output bytes. The nine-byte read straddles two 128 KiB frames.
The five-byte read spans a short final frame and the next chunk's first frame.
The 4 KiB probe used 99.15% fewer logical bytes than the full read here.
Actual costs depend on chunk layout and metadata. These counts exclude
local output I/O, process startup and network overhead.
