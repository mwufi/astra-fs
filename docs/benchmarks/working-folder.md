# How close is editing an Astra folder to local APFS?

![Where a save goes and how to reach cold media](working-folder.svg)

A working folder contains complete, regular files. An editor can use the kernel’s normal read, seek, rename and save paths while a helper publishes changes. A successful save confirms local work. **Only a successful sync and a check from another client establish that the peer has the change.** [Set up a working folder](../FINDER.md#keep-an-offline-working-copy) or [inspect the measurements](working-folder.json).

## Local operations during a blocked publication

The [harness](../../mac/Local/bench_working_folder.py) held a conditional branch update at the object store. During the stall both folders served every requested byte and completed every save. After release a separate client read the final save and edited it. The Mac picked up that edit. A 32 MiB + 1 byte original stayed off the Mac.

We repeated this with two builds, four runs each, alternating which one went first. Each run had 32 paired rounds on a fresh working folder. The branch update stayed blocked for 1.17–1.50 seconds during each run. All eight bidirectional checks passed.

### New files on APFS

Earlier builds temporarily linked staged files to their destination. A [separate experiment](../../tests/bench_apfs_links.py) showed higher costs for metadata lookups even after the extra link was gone. The new Mac implementation installs an incoming file with `renameatx_np(RENAME_EXCL)`. It cannot replace a competing file. Recovery checks the incoming file’s recorded identity if the process exits between publication and committing the journal. See the [crash tests](../../tests/test_sync_exclusive.py). This change applies when new files arrive. Previously installed files keep their original inodes.

These are median milliseconds per **whole operation**. Ordinary means a neighboring APFS directory with the same file names and path lengths. Each column pools 128 timed rounds. The two before columns are from `06f3a5b` and the two after columns from `d90ea3a`.

| Operation | Ordinary before | Astra before | Ordinary after | Astra after |
| --- | ---: | ---: | ---: | ---: |
| List, sort and stat 512 files | 3.191 | 4.445 | 3.262 | 3.234 |
| Open, read and close 512 files of 4 KiB each | 13.190 | 15.027 | 13.344 | 13.461 |
| 256 scattered 4 KiB reads on one open file | 0.272 | 0.263 | 0.273 | 0.266 |
| Scan 8 MiB in 64 KiB reads | 1.088 | 1.061 | 1.094 | 1.065 |
| Save 4 KiB, flush, fsync and rename | 0.452 | 0.447 | 0.460 | 0.452 |

Listing and checking 512 files took 35–53% longer in each of the earlier runs. After the change each run’s median was within 3% of its control. Treat small differences as noise. Saves had long tails and varied between runs. The pooled 95th percentile after the change was 10.28 ms in Astra and 8.91 ms in the control.

The benchmark alternates order on the same APFS volume. Each folder gets one untimed warmup. Timings include Python system call overhead. Contents are checked outside the read timers. The [headless desktop](../../mac/Local/BenchDesktop.swift) uses the Swift workspace, a real helper process, file events and a loopback gateway backed by Blood and Moto. The same signed native binary ran in all arms. The measurements cover warm local I/O. First download, physical SSD bandwidth, power-loss safety, Premiere decoding and WAN latency are separate questions. The JSON includes the initial 32-pair run at `22fad27` plus per-run summaries and pooled statistics for the controlled repeat.

## Getting a project ready

Four alternating pairs on a personal test workspace used 512 files of 1 KiB, a 4 KiB edit, an 8 MiB clip and a deferred original. Fresh profiles, the same native executable, no mounted-drive warmup. Both directions were checked on every run. We compared `62fb57b` to `54eb419` with the latter’s measurement script and a Blood build from `640ac3e` for both. Both the local ledger and the initial download path changed.

| Initial copy | Earlier | Batched |
| --- | ---: | ---: |
| Median time | 2,188 ms | 703 ms |
| Gateway requests for file data | 514 ranges | 1 small-file batch and 1 range |
| Pack GETs at the emulated store | 521 | 10 |
| Pack bytes | 8,916,992 | 8,916,992 |

The first copy can batch eligible small files when the personal gateway advertises support. Each result remains tied to the same revision and its contents are checked before installation. Existing folders still reconcile independently. A local APFS ledger uses SQLite WAL with full synchronization. These are loopback timings, not a prediction for Cloudflare.

## When another client can see a save

The desktop test made five groups of three rapid atomic replacements under a subfolder. Starting immediately after an idle pass puts a timer-only helper near its longest wait. Median time from the first save to a confirmed commit fell from **3,080 ms to 265 ms** when recursive file events woke the helper (`62fb57b` versus `96e81d1`). These runs used the same event test with the baseline timing assertion reversed. Polling remains necessary because [macOS can coalesce or drop notifications](https://developer.apple.com/library/archive/documentation/Darwin/Conceptual/FSEvents_ProgGuide/UsingtheFSEventsFramework/UsingtheFSEventsFramework.html). A long transfer, retry or open document can delay visibility.

## Publishing a small edit beside a render

The [upload-order harness](../../tests/bench_sync_upload_order.py) put a 4 KiB project edit and a 33 MiB render in the same sync pass. The [trial values](upload-priority.json) record all three peer-visible times per condition. The render's name sorted first. It used the native Blood gateway on loopback. Each condition ran three fresh trials with the render named first and three with the project named first. The table shows the median for the render-first cases, measured from the start of the pass until an independent client read the project edit.

| Render state | Original path order | Small files first |
| --- | ---: | ---: |
| Closed, no added delay | 312 ms | 77 ms |
| Closed, 50 ms delay per upload block | 589 ms | 77 ms |
| Open and idle, same delay | 602 ms | 81 ms |
| Changing after each first block | Not published | 114 ms |

With the new ordering, files fitting in one 8 MiB upload block publish before larger files. The render continues in the background. Under repeated render changes the 4 KiB edit became visible even though four render attempts could not finish. These are loopback results with an injected delay, so they do not predict a wide-area transfer. The source still moves a complete large file when it is stable. Finish an active render outside the working folder and move it in after close to avoid publishing intermediate versions and retry traffic.

## If the asset stays online

The on-demand drive has a different path. In [a mounted test](../../mac/Drive/bench_blocked_mount.py), one cold read was deliberately delayed about one second. A warm read and an attribute lookup on another file originally waited about 1,022 ms each. Across six trials of the concurrent reader, the warm read finished in 0.338–0.414 ms and attributes in 0.188–0.249 ms while the cold read took 1,004–1,017 ms. These were isolated synthetic trials. See the [two-clip trace](mac-editor-cut.md) and [private R2 seek measurements](../PLAYBACK.md) for other access patterns.

## Reproduce on macOS

Use a trusted native build of `drift`, Python with boto3 and Moto, and the Mac command line tools. The tests generate disposable projects. Only the last command mounts a test volume.

```sh
export DRIFT_BIN="$PWD/drift"
python3 -IB mac/Local/bench_working_folder.py --desktop-stall --pairs 32 --files 512
python3 -IB mac/Local/bench_working_folder.py --pairs 8 --files 512 --size 1024
python3 -IB tests/bench_sync_upload_order.py
python3 -IB tests/test_sync_upload_priority.py
python3 -IB mac/Local/test_offline.py Offline.test_desktop_ready_pause_resume_and_branch_switch
DRIFT_TEST_MOTO=1 python3 -IB mac/Local/test_r2_desktop.py
python3 -IB tests/test_boat_working.py
python3 -IB mac/Drive/bench_blocked_mount.py --mount
```

For a remote handoff with independent Linux clients, use the [two-guest lab](../TEST-LAB.md#three-live-mounts).
