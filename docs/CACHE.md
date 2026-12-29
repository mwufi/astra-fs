# Private disk cache

Enable the native client's local cache with `--cache DIR` or `DRIFT_CACHE`. Use a trusted, private directory outside the workspace, store and checkout. Each endpoint and store has its own 0700 namespace. Local stores use the resolved absolute path. S3 stores use the URI and `AWS_ENDPOINT_URL_S3` setting, so keep both stable across commands.

```sh
export DRIFT_STORE="$work/objects"
export DRIFT_CACHE="$work/cache"
export DRIFT_CACHE_BYTES=536870912
./drift prefetch main --metadata
./drift --stats cat main src/entry.c --offset 0 --length 128
./drift cache
./drift cache --limit 67108864
```

`cache` reports the current namespace in JSON without connecting to the store or launching the S3 worker. `cache --limit BYTES` discards the oldest installed objects until at or below the requested size. It never deletes origin objects. `--limit 0` requests removal of all verified cache entries. This is a one-time operation, and it leaves other namespaces alone.

| JSON field | Meaning |
| --- | --- |
| `objects`, `bytes` | Remaining regular cache candidates and the sum of their file lengths |
| `evicted`, `evicted_bytes` | Files actually removed and their logical byte count |
| `protected` | Eviction candidates skipped because their bytes or identity could not be verified |
| `limit` | Requested bytes, or null for inspection |
| `within_limit` | Whether remaining candidate bytes fit the limit. Check this after trimming. |

Inspection counts candidate files without rehashing the directory. It excludes links, directories, unrelated names, empty files and files over 128 MiB. A corrupt regular file with a digest-shaped name can count against the budget. Eviction verifies SHA-256 against the filename and rechecks file identity before removing a candidate. A read that finds bad cached bytes refetches from the origin. A valid fetched object can repair the corresponding regular cache entry.

## Automatic admission

- Leave `DRIFT_CACHE_BYTES` unset for unlimited admission. A new entry needs no directory inventory. Repairs check the exact filename so a case-insensitive volume cannot silently replace a differently spelled file.
- Set a positive decimal integer for a per-namespace budget. Each reader checks existing usage at its first immutable fetch. Objects larger than the budget bypass admission. Under pressure, a large namespace can free up to an additional one-eighth of the target, capped at 1 MiB, before adding the new object. Eviction is by installation mtime with digest as a tie-breaker. A read hit does not touch mtime.
- Set `DRIFT_CACHE_BYTES=0` to bypass disk cache reads and writes while preserving existing files. This also disables warming with `prefetch`. The `cache` command ignores this environment variable.
- Branch resolution always contacts the store. Publication, verification and mirroring bypass cached metadata. Each cache hit verifies bytes before use. Eviction races become cache misses. Running out of cache space leaves a successful origin read usable.

The budget covers managed file contents. Filesystem allocation, temporary writes, process memory and other stores' namespaces consume separate space. Configure all writers consistently. For a hard disk limit, provision a filesystem quota.

Use a local Linux or macOS filesystem with working directory `flock` and nanosecond timestamps. The engine opens the private namespace without following a final symlink. Writers and trims lock that directory and use its descriptor for enumeration, verification, staging, rename and removal. A concurrent rename of the namespace cannot redirect an operation to its replacement. Cache operations require no procfs. A failed staging write leaves the previous entry in place and the verified origin read usable.

A reader can reuse a conservative byte allowance while directory identity and timestamps match. Contention, a changed generation, insufficient room or non-advancing timestamps trigger a fresh inventory. Avoid modifying a live cache by hand. Clients with different budgets, coarse filesystem timestamps and external writers can invalidate capacity estimates. Use `cache --limit` after quiescing writers to check and enforce a final target.

## Validation

Run `blood test --release --engine native -k cache` to check lock retention across a directory swap and cleanup after a failed rename. Run `python3 tests/test_cache.py` against a built binary for competing processes, interleaved admissions, endpoint isolation, invalid objects and links, filename aliases, partial write recovery, safe trimming and cache bypass.

In a six-trial development comparison on a shared Boat x86-64 guest with Blood 0.0.25, each native `serve` process opened a pinned commit and read four bytes from each of 1,024 distinct 4 KiB files. Each trial used a fresh application cache and verified every response. The OS cache was left alone. The median time was 171 ms both without a limit and with a 32 MiB limit, versus 1,475 ms in a control build that inventoried the namespace on every admission. These figures cover a directory store and native pipes. They exclude kernel mounts, network storage and compilation.
