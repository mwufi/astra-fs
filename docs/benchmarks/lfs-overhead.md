# Git LFS overhead for 32 small assets

**Selecting three paths cut native launches from 64 to 6 and logical reads from 128 to 12.** Each cold Git LFS object cost two Blood processes. The [standalone adapter](../../scripts/astra-lfs) ran `head main` for the current commit, then `cat` on the pinned object path. Each `cat` read the commit, one metadata page and the complete 32 KiB asset. The `head` column counts reads of the 64-byte branch ref.

| Operation | Files | Blood processes | `head` | GETs | Pack ranges | Bytes read | Median ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Git LFS pull | 3 | 6 | 3 | 12 | 3 | 106,107 | 565.46 |
| Git LFS pull | 32 | 64 | 32 | 128 | 32 | 1,131,808 | 2590.88 |
| Pinned OID checkout | 3 | 1 | 0 | 5 | 0 | 100,841 | 16.46 |
| Pinned OID checkout | 32 | 1 | 0 | 34 | 0 | 1,051,113 | 37.26 |
| Pinned packed checkout | 3 | 1 | 0 | 6 | 3 | 100,354 | 15.15 |
| Pinned packed checkout | 32 | 1 | 0 | 4 | 0 | 1,050,626 | 58.49 |

The three selected shots (00, 15 and 31) hold 98,304 bytes. All 32 hold 1,048,576 bytes. Read totals include metadata. GETs are logical store reads from native `--stats`. Pack ranges are the subset inferred from the verified [chunk layout and read path](../../read.blood) and [fetch implementation](../../objects.blood). With caching off, `cat` calls `store.range` even when the requested chunk spans an entire one-object pack. This local test measures no HTTP traffic.

## Choosing a checkout

* **Git LFS** fills both the Git LFS cache and the original working paths. `git lfs checkout` alone on an empty cache left all 32 pointers intact and ran zero Blood processes. `git lfs pull --include=… origin` fetched exactly the three selected objects. A full pull in a separate fresh clone fetched all 32. Repeating either pull with cached data ran zero Blood processes.
* **Pinned OID checkout** reads the same Astra store in one process with the commit already known. It loads metadata once and reads one whole pack per selected object. Its outputs have `lfs/aa/bb/<oid>` paths. Git still needs the pointer-to-path mapping and cache population.
* **Pinned packed checkout** uses a separate `drift push` of the same files under their original names. One 1 MiB pack holds all 32. Repeated `--only` arguments read three disjoint spans. A full checkout reads the pack once. This works for snapshot consumers who can skip Git integration. Keep a sparse checkout separate from any whole-tree publication so omitted paths stay intact.

## Retry cost

After empty-store initialization, `git lfs push --all origin` launched 32 `head` and 32 `lfs-put` commands. Repeating that push left the branch pin, file inventory and SHA-256 of every stored file unchanged. It still launched 160 commands (64 `head`, 32 `lfs-put`, 32 `stat`, 32 `cat`) to attempt publication and verify existing objects. This exercises duplicate delivery. It does not simulate a lost network reply.

## Reproduce

Run with Git, Git LFS, Python 3.10+ and a trusted release build of `drift` on POSIX.

```sh
DRIFT_BIN=/absolute/path/to/drift python3 -IB examples/lfs-range/bench_lfs.py --runs 3
```

The [benchmark](../../examples/lfs-range/bench_lfs.py) uses disposable local repositories, deterministic SHAKE-256 data, a file-only Git transport and one transfer worker. It checks pointers, cache contents, snapshot layouts and every restored byte. It prints JSON with samples and counts. A separate untimed pass logs native commands and counters.

We ran on macOS 27.3.1 arm64 with Git 2.54.0, Git LFS 3.8.1, Python 3.12.8, adapter `233ca34` and Blood `drift` 0.7.1 (`22be804`). Medians cover three wall-clock trials with fresh Git LFS caches and output directories. Timing includes process startup, local reads and output writes. It excludes clone, publication, pin discovery for native checkout and independent verification. We did not flush the OS cache. Pulls ranged from 459 to 1,808 ms for three files and 603 to 2,792 ms for 32 on a shared Mac at reduced scheduling priority. Command and read counts were stable across runs. Metadata sizes and timings varied. These results do not predict cloud latency.
