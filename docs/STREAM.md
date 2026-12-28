# Pinned range reader

A foreground mount starts one native `drift serve REV` process. Blood resolves the branch once, validates the tree and sends its commit ID and index over a private pipe. The same reader serves every cache miss until unmount. For an S3 store this also reuses one SDK worker and its connection pool. Sealing a writable mount runs a separate conditional publication.

```sh
mkdir "$work/mnt"
python3 bridges/mount.py --bin ./drift --store "$DRIFT_STORE" \
    mount main "$work/mnt" --stats
# In another shell, after readers have closed their files
fusermount3 -u "$work/mnt"
```

The per-mount memory cache holds up to 512 verified buffers of at most 128 KiB each. All reads share the same verification frames relative to each chunk, including a shorter tail. The adapter batches contiguous misses in up to 1 MiB native requests. A repeat of a warm range can still count as a full response at the HTTP gateway even when it causes zero new reads from object storage. The adapter builds cumulative chunk offsets on demand, retaining at most 64 arrays for binary search. The engine still walks the file’s locators for a native request. The default strategy reads ranges, which suits scattered reads in large assets. For a compiler opening adjacent headers, add `--prefetch-packs` to the mount command. On first access to a shared pack up to 4 MiB, Blood fetches and verifies the whole pack and retains it for subsequent requests. The next whole pack replaces it. A standalone large chunk still uses range reads. A full pack already in the disk cache can also become the current in-memory pack in either mode, up to the v1 maximum of 16 MiB. Fetching a shared pack can transfer many unused bytes on sparse workloads.

`--stats` writes native logical object counters to stderr when the reader exits. These cover startup and reads, excluding publication and SDK retries. Compare with `--legacy-reader` to launch a separate process for head, index and each uncached range. Under that switch, sum one stats record per command. The two reader switches are mutually exclusive.

## Pipe protocol v1

This is a local, single-client interface with no listener. All integers are unsigned 64-bit little-endian. Only one request may be outstanding. Use the native executable and bridge from the same revision.

| Direction | Bytes | Meaning |
| --- | --- | --- |
| Reader → client | 8 + 64 + 8 | ASCII `DRIFT/1` followed by LF, lowercase ASCII commit ID, index byte count |
| Reader → client | index byte count | JSON path-to-attributes object in sorted native row order, as emitted by `drift index` |
| Client → reader | 8 + 8 + 8 | Zero-based row in that index, byte offset, exact byte count |
| Reader → client | 8 + reported count | Verified byte count followed by raw bytes, or zero for a failed integrity check |

Use the emitted member order for row numbers, counting the root at zero, directories and symlinks included. Only request regular files. This avoids filename parsing in the request stream, including for names containing tabs, newlines or leading dashes. The bridge caps the startup index at 512 MiB and validates it before mounting.

Read requests must be entirely within the file, with a length between 1 byte and 1 MiB. The adapter handles EOF and zero-length reads locally and splits larger requests. Blood buffers one response until every covered range has passed verification. A zero reply fails the whole request with EIO. No unverified prefix is returned. A malformed request, interrupted input or store transport failure terminates the reader. Closing stdin at a request boundary shuts it down normally.

The bridge gives startup and each native response 120 seconds. A broken or stalled pipe fails the current operation and tears down the process group. The next uncached request opens the exact pinned commit again. This never follows a moved branch. Closing the mount releases the reader and its SDK worker before any seal attempt.

Run `python3 tests/test_stream.py` with a built binary for protocol, fault and worker-reuse coverage. Set `DRIFT_BIN` to use another build.
