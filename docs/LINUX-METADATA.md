# Linux live metadata on a package tree

The median warm `scandir` walk with file-type checks dropped from 5,642 ms to 177 ms on the live mount, a 32× speedup. Returning file types and inode numbers from one locked directory snapshot lets `scandir` classify entries without looking up each child. Explicit `lstat` still crosses FUSE for path components. A full warm stat pass took 4.13 seconds on the updated mount and 27 ms on local storage.

## Linux mount and local temporary files

Median wall time in milliseconds for a complete pass. Each first pass runs in the order shown. The first directory walk therefore follows the file stats. Warm columns pool two subsequent passes per mount.

| Operation | Local first | Before first | After first | Local warm | Before warm | After warm |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 10,200 full-path `lstat` calls | 26.75 | 6,421.93 | 3,211.18 | 27.23 | 5,575.10 | 4,129.14 |
| 405 `listdir` calls | 5.64 | 293.11 | 150.90 | 6.18 | 211.64 | 184.33 |
| 200 `readlink` calls | 0.39 | 45.33 | 30.14 | 0.40 | 47.74 | 56.77 |
| 405 `scandir` calls with type checks | 13.92 | 6,080.08 | 197.48 | 13.70 | 5,642.45 | 176.51 |

Timings varied widely on the shared guest. Warm typed walks took 4,862.39–12,402.06 ms before and 138.91–1,160.20 ms after. Warm names-only listings took 149.42–541.78 ms and 97.98–1,177.87 ms respectively. Warm `readlink` was slower through FUSE despite lower direct callback time. The wide overlap in listing, link and full-path stat times limits conclusions about smaller changes.

## Inside the adapter

The same fixture ran directly through `scripts/astra_mount.py` in a process separate from the gateway. These times exclude the kernel and mfusepy.

| Callback workload | Before first | After first | Before warm | After warm |
| --- | ---: | ---: | ---: | ---: |
| 10,200 `getattr` calls | 198.03 | 54.83 | 171.72 | 69.97 |
| 405 directory opens, reads and releases | 10.80 | 8.98 | 12.29 | 10.96 |
| 200 `readlink` calls | 1.88 | 0.52 | 2.09 | 0.50 |

Median warm `getattr` CPU time fell from 149.94 to 50.38 ms. An extra `cProfile` pass found 60,200 component lookups on the baseline. Exact hits now use the drive's current path index under the existing lock. Misses still walk components for Unicode matching and path errors. The adapter continues to read current attributes including unflushed changes. Linux fills the stat buffer directly and splits the common nanosecond timestamp once.

## Loading the tree

Both versions use the same loader. The changed callbacks run after the initial tree load. The before and after columns show median wall times. The range and median client CPU columns pool all eight runs. The first tree fetch is included in the filesystem open time.

Cold means the first tree request to a fresh loopback gateway after seeding its store. Warm tree requests repeat the full fetch and validation over the same connection. Polling an unchanged branch skips that work. The host page cache stayed enabled.

| Stage | Before ms | After ms | Range ms | Client CPU ms |
| --- | ---: | ---: | ---: | ---: |
| First tree fetch and validation | 208.53 | 312.19 | 178.67–537.16 | 42.81 |
| Repeated full tree fetch and validation | 121.37 | 113.34 | 65.51–318.66 | 40.32 |
| Open filesystem including first tree and journal | 368.05 | 413.42 | 315.86–783.09 | 100.99 |
| Poll unchanged head | 1.16 | 1.67 | 0.77–6.88 | 0.34 |
| Start a separate FUSE daemon with warm gateway | 409.09 | 459.40 | 309.71–736.27 | — |

Validation checked 10,604 paths. The shared restore profile spent the most self time indexing nodes. The adapter's median peak resident memory was 42.89 MiB at open for both versions. After the scan it was 45.24 MiB before and 45.15 MiB after. Repeated full tree loads raised those peaks to 60.56 and 60.68 MiB respectively. Peaks include the interpreter, workload and temporary decoded trees. Every run reported zero gateway file payload bytes.

## Reproduce

Use a regular Linux user with `/dev/fuse`, fusermount3 and mfusepy 3.2.0. Each run uses a disposable local gateway and native temporary directory. Run in a checkout of the benchmark alone (`1a91449`, based on `25aa1a1`) and again with the adapter change (`9e670a1`).

```sh
blood build --release -o drift
DRIFT_BIN="$PWD/drift" python3 -IB tests/bench_linux_metadata.py --fuse --packages 200 --repeat 2
```

Four pairs ran in both orders, twice per order, on a shared x86-64 Linux guest with Blood 0.0.25, Python 3.12.3, libfuse 3.14 and SQLite 3.45.1. SQLite used WAL with full synchronization. FUSE used direct I/O and zero entry, attribute and negative timeouts. Local columns pool all eight control runs. The generated `node_modules` tree has 200 scoped packages of 50 distinct 4 KiB files each plus 200 relative `.bin` links. The harness verifies names, file sizes and types, and link targets. It makes no registry requests.
