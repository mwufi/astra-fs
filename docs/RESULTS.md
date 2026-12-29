# Astra FS verification

## 0.7.3 local working folder

The 0.7.3 local working folder holds ordinary, complete APFS files and publishes eligible changes in the background. The separate Finder drive reads remote originals by range. A successful local save does not mean another machine has received the edit.

The native Blood and Moto [working-folder runner](TEST-LAB.md#check-the-local-working-folder) passed 219 Python cases and the Swift offscreen presentation check. The signed [0.7.3 app source](https://github.com/mwufi/astra-fs/commit/6620b2c3fd250b14454f1ac3e6beeff12cbf3f34) passed 50 reported packaged Mac integration cases, with one intentionally skipped, covering Finder, NFS, playback, range seeking and folder sync. The open-unlink and open-replace kernel-handle cases also passed. The [stale-head drill](SYNC-RECOVERY.md) passed two native Blood restart cases. These are generated fixtures, not a live R2 or production endurance test.

The [two-guest Boat run](benchmarks/boat-three-073.json) used the pinned Blood/storage tree `e628ebb9575331be16ccbcf4c43dbcac0b1fa673` at pre-publication revision `b4013ba`. The [public equivalent](https://github.com/mwufi/astra-fs/commit/9552b3b97343a14e116919c1630d120e9d27faf1) has the identical Git tree after author identity normalization. Both guests built the same executable, passed 68 native tests and 600 randomized filesystem steps; one also passed 10,000 steps. They agreed on one conditional-write winner, recovery and integration. A fresh build from the mounted source was promoted and verified independently. Two Linux FUSE mounts and one Mac NFS mount exchanged edits, a rename and a deletion, then verified the complete asset and history. The Mac ended with zero pending edits and conflicts. The three mounts read 262,240 file bytes in 13 ranges without a whole-file read; they sent 27 bytes beyond the 16 MiB seed. Reopening a pending 40-page save published 40 changed bytes, then an independent reader verified the entire file. A separate ordinary Mac folder exchanged a small edit in both directions after relaunch while a 32 MiB original stayed deferred. Both disposable guests were stopped. Later app copy and eject changes leave the Blood/storage source unchanged.

In [paired warm APFS trials](benchmarks/working-folder.md), listing and statting 512 files took 3.234 ms in the Astra folder and 3.262 ms in a neighboring ordinary folder. Reading 512 small files took 13.461 versus 13.344 ms; a 4 KiB fsync-and-rename save took 0.452 versus 0.460 ms. The differences are within trial variation. A [separate loopback trial](benchmarks/working-folder.md#publishing-a-small-edit-beside-a-render) made a 4 KiB edit peer-readable in 77–81 ms while a 33 MiB render was queued. These numbers describe warm local I/O and a loopback sync case, not WAN, physical cold storage or Premiere performance.

The folder excludes dot and protected paths; visible links stop a sync pass, so an active `node_modules` tree needs the [archive workflow](FINDER.md#keep-an-offline-working-copy). Large originals are deferred by default and remain available through the on-demand drive. This is a review build; [production gates](ROADMAP.md) remain open.

## 0.7.2 release checks

The [Boat run](benchmarks/boat-three-3c91fcc.json) used `3c91fcc` (build 14), two Linux FUSE guests and a Mac NFS volume. The guests produced identical executables. Each passed 68 native tests and completed 600 randomized filesystem steps. One ran another 10,000 steps. Exactly one concurrent writer advanced the branch. Both peers agreed on the winning, recovered and integrated commits.

| Exercise | Verified result |
| --- | --- |
| [Three mounted clients](TEST-LAB.md#three-live-mounts) | The clients exchanged edits, a rename and a deletion. They read 262,240 file bytes in 13 ranges, with no whole-file reads, and uploaded 27 bytes beyond the 16 MiB seed. The Mac finished with no pending edits or conflicts. A ten-byte patch cost the gateway a 128 KiB read and a 128 KiB write. |
| Journal restart | The reopened client published 40 one-byte edits in one patch without reading file data. The gateway read 5 MiB and wrote 128 KiB. Linux verified the complete asset digest and history. |

The separate [experimental layer suite](benchmarks/layer-boat-3c91fcc.json) passed 179 Python tests and five native tests with FUSE, Moto and fault injection. Its grouped sync checks covered correctness only. Mounted performance and remote durability remain unmeasured here.

### Mac diagnostics

The [loopback checks](TEST-LAB.md#mac-playback-and-drive-diagnostics) used generated files and injected delay. They do not predict live network or editor performance.

With the 0.7.2 loader and 80 ms added per GET, the [first traced H.264/AAC run](benchmarks/av-startup-072.md) produced a picture 176 ms after Play. The playhead first advanced at 4.167 s. AAC reads triggered 46 range fetches before movement. With the audio index hidden in a control run, movement began at 0.709 s.

Across [three mounted 0.7.2 trials](benchmarks/mac-editor-072.json), repeating the jumps and scan added zero pack GETs. In [eight alternating pairs](benchmarks/mac-editor-pairs.json) with the same release binary and 80 ms added per pack GET, the later `0e27486` adapter cut a cold 4 MiB scan from 32 GETs to six. Median scan time fell from 2.972 s to 0.571 s. Both adapters still fetched 2 MiB in 16 GETs for 16 scattered 4 KiB reads.

## 0.6.0 review build

The fixtures used disposable data on 28–29 December 2026 UTC. The [large movie exercise](CLOUD-VIDEO.md#mounted-file-and-cross-machine-edit) and [live mount exercise](#live-mounts) used separate guests. Neither retained an active service.

### Build 11 with writable Finder and cloud agents

The [Mac installer](benchmarks/mac-06-build11.json) and [media worker](benchmarks/media-06-build11.json) used [340d556](https://github.com/mwufi/astra-fs/commit/340d55692d6c05693cdca43b2eb1b21a430b90c9). The first two-worker attempt stopped on five errors in the rename test adapter. The adapter still expected three return values after the patch accounting change. [8f50b59](https://github.com/mwufi/astra-fs/commit/8f50b592ec6542e723c21938828a7aa44f74fa77) changed one line in that test. The rerun and Linux packages use this revision. All three successful worker builds produced the same Blood executable. After teardown the Boat inventory was empty.

| Exercise | Result |
| --- | --- |
| [Finder](FINDER.md) | After updating the app, the existing Favorite still opened the folder containing the mounted disk. The toolbar also opened the disk directly. Finder showed regular MP4 files. A read-only CLI clone transferred no movie data. One 64 KiB range from the installed sample matched the end of the bundled movie. The branch did not change. |
| [Three mounted clients](benchmarks/boat-06-build11.json) | Two Linux FUSE clients and an isolated Mac volume exchanged a request, a ten-byte edit, a reply, a rename and a deletion. The Mac finished with zero pending edits and zero conflicts. The clients read 655,434 file bytes in 14 ranges and sent 27 bytes after the 16 MiB seed. Linux verified nine commits. |
| Journal restart | A separate writer read 5 MiB while editing one byte on each of 40 pages. A fresh instance reopened the journal, sent 40 bytes and read zero file bytes. The gateway read one 16 MiB pack and wrote one 16 MiB pack. Linux verified the complete asset against an independent hash and checked the ten-commit history. |
| [Video](CLOUD-VIDEO.md#build-11-handoff) | A mounted file seek retrieved 2,560,660 bytes of a 2,154,238,612-byte MP4. A 12-byte edit and its reversal each rewrote 857,508 bytes at the gateway. The worker verified 14 commits and the complete restored movie. The original stalled during playback. The optional viewing copy played five seconds in 5.15 seconds. |
| [Independent writers](TEST-LAB.md#concurrent-writers-without-a-mount) | In an offline Linux container, eight clients attempted 128 saves across eight journal reopens. The final tree contained 64 independent results, 56 conflict siblings and one current shared file. A reader verified the pinned baseline. Blood verified all 251 commits. |

The Mac passed 257 cases across 26 test runs, including two mount locations, all 38 folder sync tests and 12 simulated eject and inspection failures. One integration case required the Linux executable. The installed application matched the read-only disk image. Apple silicon and Intel binaries were present. Only Apple silicon ran the app. See [transfer counters](PLAYBACK.md#regular-files-in-macos) and [desktop limits](#desktop-and-production-limits).

On the [two Linux workers](benchmarks/boat-06-build11.json), each passed 326 Python cases across 26 suites, skipped six macOS attribute cases and passed 21 native tests. One repeated the native tests under ASan, UBSan and guard mode. The pair completed 11,200 randomized operations. One conditional writer won the race. Both workers read the recovered edit on a separate branch. A rebuild on the mounted source produced the same executable.

The [storage and writer probes](benchmarks/workloads-06-build11.json) include cold directory-store workloads. Selecting one 4 KiB file among 32,768 empty neighbors cost 16,603 bytes including metadata in three logical reads. A separate 4 KiB request inside a 16 MiB asset fetched a 128 KiB frame plus metadata. A 512 MiB replacement with 4 KiB changed passed an exact restore under a 256 MiB process limit. Replacement read 534,852,625 bytes and wrote 2,393,511 bytes. Small uploads can still cause substantial backend work.

The new [local drive check](TEST-LAB.md#test-the-drive-before-starting-vms) caught the five errors on the first pin. With the corrected pin it passed 152 cases on macOS and 146 on offline Linux, with six macOS-only skips. These runs repeat a subset of the cases above.

The extracted [agent kit](AGENT-KIT.md) published a sample, replayed without another upload, made a timestamp link and retrieved one MiB in a single range. After an atomic move and replacement the old revision still returned the original bytes. On Linux, Blender 5.3.1 produced the same 4,096 pixels from the [selected scene](benchmarks/workloads-06-build11.json) and the full scene. The sequence scanner flagged a dependency it could not resolve. An explicit manifest selected six files for frames 101–103. All three renders matched, and the missing and altered input controls failed as expected.

The Linux distribution ran the demo on offline Ubuntu 24.04 without Python or a compiler. In a separate container 150 cases passed across 11 suites covering the TLS proxy, gateway, CLI, folder sync, media, backup, storage and packaging. Six macOS-specific and two opt-in mount cases were skipped there. A container with FUSE enabled ran all ten mount cases, including those two, plus 29 filesystem and 20 rename recovery cases. All 59 passed. Both Linux and Python archives reproduced byte for byte from the pinned inputs.

| Build 11 artifact | SHA-256 |
| --- | --- |
| Git archive for the two workers | `6b04960dccc899b33f4572d13f3de2baf831d4e9ed62eb41276345b9d51ac3e2` |
| Git archive for the Mac and movie worker | `ebb7ca05c6f7bcfea5ae3f03a2eddb2e5ef2d34cbb58aef719945ff8efb6f06f` |
| Blood executable | `7793de8de738b4f5ca06f17e81cdd5556e18aa843a60490e64e7fa9802482a4a` |
| Linux distribution | `6238ade3afeb391dd088fed227f842d1cb5605c76609fddc1674511d2e278e8a` |
| Python agent kit | `f1273d6d39e792cd2b41843b3582a3685f9a53c697e33a30b9cb92cd2b655c76` |
| Ad hoc universal Mac disk image | `c56b1ec01add22346438f4936de3d4694cd504d9c9ea86ee935e00c4e167d774` |
| Ad hoc universal Mac zip | `a9e478291858f71310ba0abd7ba3c0ded6763e60e9dc8ea5687def2add629461` |

### Build 10 with sparse restart recovery

**Use a later build for offline editing.** Follow-up tests exposed a race in this build when an editor changed the local bytes while preserving file size and modification time. [The sync fix](https://github.com/mwufi/astra-fs/commit/9e4c00ec2b7f5e3f658027cc3aac7202cf44c78a) rechecks displaced contents and avoids trusting the timestamp of a newly installed file. [The Finder fix](https://github.com/mwufi/astra-fs/commit/d9496050ed457deeaa80f7502a8efbc01a8a74d2) keeps the helper serving a confirmed volume through transient inspection and eject errors.

Three temporary guests built [270dc4a](https://github.com/mwufi/astra-fs/commit/270dc4a507c953ed41d2295873b29b6c1a7876f6). The [two build workers](benchmarks/boat-06-build10.json) each passed 304 Python tests in 25 suites and skipped four Darwin-specific tests. Both passed 21 native Blood tests. One also passed all 21 with each of ASan, UBSan and guard mode. They completed 11,200 randomized operations together. The mounted rebuild matched the original executable and only one racing writer advanced the branch. The next inventory after shutdown was empty.

| Exercise | Result |
| --- | --- |
| Three live mounts | Two Linux FUSE clients and an isolated Mac volume exchanged edits, a rename and a deletion. The nine-commit history verified. Client traffic was 655,426 file bytes in 13 ranges and 27 uploaded bytes beyond the seed. The Mac finished without conflicts or pending changes. |
| Cold journal recovery | After 5 MiB of initial page reads, a writer queued one-byte changes on 40 pages. Reopening the client sent one 40-byte patch and requested zero file bytes. The gateway read and wrote 16 MiB each. Linux verified the entire asset and the ten-commit history. |
| [Video](CLOUD-VIDEO.md#build-10-handoff) | A regular mounted MP4 opened at 145.84 seconds after 2,560,660 bytes. A 12-byte client patch rebuilt 857,508 bytes. The worker verified 14 commits and the restored original. |
| [Mac](benchmarks/mac-06-build10.json) | 197 tests passed in 24 runs, including both desktop mount locations, with one Linux-only skip. The installed bundle matched the read-only installer. The existing Favorite opened the disk and its real MPEG-4 files. Dropping a local draft beside the disk raised the outside-drive warning in the fixture. |
| Transfer accounting | On a 91,285,143-byte movie the app reported 452,247 bytes through the first seek. Two replays added zero bytes. Changing quality twice added 262,144 preview bytes and 452,247 repeated original bytes. The final 9,424,174 bytes matched the loopback gateway. |

The extracted agent kit published a sample, retried, linked to a timestamp, fetched exactly one MiB, renamed and replaced a file and read the previous version. The extracted Linux CLI ran offline on Ubuntu without Python or a compiler. Separate checks covered TLS, backup, restore, ten FUSE tests, 29 shared filesystem tests and 20 rename recovery tests. In Blender the sparse and full render matched all 4,096 pixels, including every frame of the three-frame sequence.

The archive hashes identify the contents used here. The packaging script at [8a27e29](https://github.com/mwufi/astra-fs/commit/8a27e299eb4e78b6ad82760ee52ebd6009944344) points the generated Linux quick start at the report on `main`. The packaged source is the tested revision.

| Build 10 artifact | SHA-256 |
| --- | --- |
| Git archive | `f201a4d252173adae047321b6e0c2ce1db45266d3b7d55a9eb2ee3a51861794e` |
| Blood executable | `7793de8de738b4f5ca06f17e81cdd5556e18aa843a60490e64e7fa9802482a4a` |
| Linux distribution | `6cf0d0ee3e5a0a5e7e06bc22107675f77ddd1090e061eee6b2d150161dd75038` |
| Python agent kit | `9693997841090cc4ffa50d23cd7fa0d7946116bc2ca3c60807d98b056c56a7cf` |
| Universal Mac disk image | `6a777f50d5a61e975fc311e1ef7279b819a5b9ca3d375cbf3fa7073288493b3b` |
| Universal Mac zip | `0eb383f94cedd9463b118e396c828e0e6a450cc370c8d1233d1d43a67a74326d` |

### Build 9 with real Finder files

Three temporary Boat guests built [the same revision](https://github.com/mwufi/astra-fs/commit/4e7b10c12c35dc7e1aa85f240fe8d2ad2e336369). The [two build workers](benchmarks/boat-06-build9.json) each passed 293 Python tests across 24 suites, excluding four Darwin-only tests per machine. Both passed 21 native Blood tests. The second also passed all 21 in each of ASan, UBSan and guard mode. They performed 11,200 randomized operations in total. A mounted self-hosted rebuild produced the same executable, and the publication race accepted one writer. The three guests stopped and the next inventory was empty.

| Scenario | Observed result |
| --- | --- |
| Two live Linux FUSE clients and one Mac volume | The [nine-commit exchange](#live-mounts) transferred 655,426 file bytes in 13 ranges. Uploads beyond the 16 MiB seed totaled 27 bytes. No pending Mac writes or conflict copies remained. |
| Seek the [2.15 GB movie](CLOUD-VIDEO.md#build-9-handoff) | The Mac opened the ordinary MP4 path and decoded frame 3,646 at 145.84 seconds with 2,560,660 file bytes. The worker verified the restored movie by SHA-256 and checked 14 commits. |
| [Mac review](benchmarks/mac-06-build9.json) | 188 cases passed over 22 test runs on Apple silicon. The two skips were the Linux-only native CLI integration and optional legacy WebDAV mount. The installed bundle matched the read-only disk image. |
| Finder sidebar | A Favorite saved in an earlier build still opened the local parent after upgrading. The mounted disk appeared inside as **Astra FS**. Finder showed ordinary MPEG-4 movies with their real names and sizes. The separate [Locations prototype](FINDER-LOCATIONS.md) had no registered system domain. |
| [Standard Mac media frameworks](PLAYBACK.md#regular-files-in-macos) | Three additional local runs decoded the 38-second frame of a 91 MB movie, then played two seconds. Each Quick Look thumbnail used less than 0.5 MB on a fresh mount. |

The Mac case count includes runs of the same desktop tests in two mount locations. The media framework repeats are separate. The [desktop movie counter](benchmarks/mac-06-build9.json) reported 577,882 bytes at the first seek to 38 seconds. Replaying the same segment from the cache added no traffic. Switching to the viewing copy and back added 262,144 bytes of preview data and 577,882 repeated original bytes. Final received bytes matched the gateway at 9,675,444.

The extracted agent kit published a sample and repeated the command without extra data. A viewer followed a pinned reference to fetch one MiB. An agent renamed and replaced the file in a single revision, retried safely, and the viewer could still read the old name at the original revision. The Linux archive ran the demo on an offline Ubuntu system without Python or a compiler. Separate containers exercised the gateway with TLS, backup and restore, all ten mounted Linux tests, 25 shared filesystem tests and 20 rename recovery cases. The Blender trial below also passed with the same binary.

| Build 9 artifact | SHA-256 |
| --- | --- |
| Git archive | `88d9edde4fc324fe1ca0eb42bbc4aff7c409f37099b16ec583108df35443409a` |
| Blood executable | `7793de8de738b4f5ca06f17e81cdd5556e18aa843a60490e64e7fa9802482a4a` |
| Linux distribution | `c4bfbac4de023bf33ff02aad32c2210c3b067be6fd52fba4852bcdd24c16151e` |
| Python agent kit | `7c2006411ae29ce97b7b675003f5138254e60f8d315ca0940c1eafc52df78956` |
| Ad hoc universal Mac disk image | `6311c633c4a8c119081edcdb63efe32923cb87b2af906606f7cc3f250bb6f4d3` |
| Ad hoc universal Mac zip | `fea185f392984de1ec94127f84d8213d53852247dc79c359086ec83ae6322d90` |

### Build 8 with a mount-free working copy

[Revision 981a772](https://github.com/mwufi/astra-fs/commit/981a7725a0393b76c260375fe0f3c2e8e7f6e611) adds the [offline folder](FINDER.md#choose-which-files-to-keep-on-this-mac) and includes the regular-file rename recovery tests. In a [fresh two-guest run](benchmarks/boat-06-build8.json), each guest passed 284 Python tests across 24 suites, excluding four Mac-only attribute checks. Both passed 21 native tests. One also passed the three instrumented configurations. The runs covered 11,200 randomized operations in total. The self-hosted rebuild matched both guest binaries and the earlier movie trial below.

The two live Linux mounts and an isolated writable Mac mount repeated the [exchange](#live-mounts). They uploaded 27 bytes after the 16 MiB seed, read 655,426 bytes in 13 ranges, and left zero conflicts or pending writes on the Mac. All nine commits verified. The guests were stopped and the next inventory was empty.

On Apple silicon, 15 test runs passed 144 test cases including repeated runs with a different mount location. One legacy WebDAV mount case was skipped. All four Mac-only attribute checks passed. The offline fixture transferred only the four-byte note on first sync, skipping a movie one byte above the 32 MiB cap. It resumed after a paused edit and a second client saw the new bytes. The desktop bookmark checks used isolated data.

| Build 8 artifact | SHA-256 |
| --- | --- |
| Git archive | `09d61873ad120f6d53dfa54ee095725a82f56e084a27afe5be82618bc542ceae` |
| Blood executable | `7793de8de738b4f5ca06f17e81cdd5556e18aa843a60490e64e7fa9802482a4a` |
| Linux distribution | `5b4a2d2ccc26c3f898672d727f368feb78d82280470472919610e36f2213438e` |
| Python agent kit | `1085860c115fa5460015ca3071f330f8fdafdacbd3fc57c0618a7c9614d1c1b1` |
| Ad hoc universal Mac disk image | `51f48336b305d87e4717e130cbae2dd00dad0cf359812b93e8686bdb03ee3fdc` |
| Ad hoc universal Mac zip | `c13b96fba0fc5069b54e6e7a855e01fc76d70227968970380ae3cc50abfbdab0` |

### Repeated release checks

The [second three-client run](benchmarks/boat-06-final.json) and [second video trial](benchmarks/media-06-final.json) both used [0e18013](https://github.com/mwufi/astra-fs/commit/0e18013f02ad00051facab1cc054231842392683). All three Linux guests built the same executable. The two build guests each passed **255 Python tests in 23 suites**, including 25 tests for the shared drive and its durable journal, and 21 native tests. The second guest reran the native tests under ASan, UBSan and guard mode. Both completed 600 randomized operations and the second guest completed another 10,000. Rebuilding from a pinned mount produced the same binary. The conditional race again accepted one writer. The three live clients repeated the exchange below with identical byte counts, no conflicts, no pending Mac writes and a verified nine-commit history. The media guest completed the restore and verified all twelve commits after the Mac edits. All three guests stopped. A subsequent Boat listing was empty.

| Artifact | SHA-256 |
| --- | --- |
| Git archive | `8f7ebcd3670f4fb247cb292239b5bb42dd61b79691fd75f3d2d22397b2e6e5ef` |
| Blood executable | `7793de8de738b4f5ca06f17e81cdd5556e18aa843a60490e64e7fa9802482a4a` |
| Linux distribution | `aa956254791bd119f2690099526c7acc60ce142f82d39fef1380754d8cab2285` |
| Python agent kit | `313d9b0c13bc70bde13e97b54949e6ab43c1d72920801e983929381975440693` |

The extracted Linux archive ran the demo in an offline Ubuntu 24.04 container without a compiler, Python or Blood. A second container ran the gateway, TLS, CLI, sync, media, backup and storage checks. A separate offline container with `/dev/fuse` ran all nine Linux mount tests and the 25 shared drive tests from the release archive. The extracted Python kit on macOS published the sample, replayed it without transferring more file bytes, produced a pinned link to 12.50 seconds and returned exactly one MiB matching the source for a viewer.

### Live mounts

Two independent Linux guests built [a666de2](https://github.com/mwufi/astra-fs/commit/a666de29f2e4bab7947bf5af73d74dd06de8a8d6) using Blood 0.0.25. Each passed 21 native release tests and 229 Python tests in 22 suites. The second guest also passed the native tests under ASan, UBSan and guard mode. Both ran 600 randomized filesystem operations against a reference, and the second guest ran another 10,000. A third build from a mounted copy matched both executables. A conditional write race produced one winner and one rejected stale write.

The [three-client report](benchmarks/boat-06.json) records the following exchange. Each machine had a separate short-lived grant for the same directory. Both Linux workers used FUSE 3. The Mac used an isolated native NFS volume on a private local socket.

1. Worker A created a request. Worker B read it and changed ten bytes near the end of a 16 MiB test asset.
2. The Mac read the request and the edited bytes, wrote an answer to a temporary file and renamed it into place.
3. Worker A saw the answer and renamed its request. B saw both names change and removed the answer. A and the Mac observed the deletion.
4. The Mac had no pending edits or conflicts. The gateway reported exactly the expected directory, renamed request and modified asset. The Blood engine verified all nine commits. Both mounts on Linux exited cleanly, the test volume on the Mac detached and the guests stopped.

The gateway served 655,426 file bytes across 13 ranges with zero whole-file reads. Clients uploaded 27 bytes after seeding the asset. Ten bytes were a patch. That patch required 16 MiB of reads and 16 MiB of writes at the gateway. These measurements exclude protocol overhead. The fixture tests coherence at explicit observation points. It sets no latency guarantee.

### Desktop and production limits

The [reproduction steps](TEST-LAB.md) separate mounted files, ordinary folder sync and pinned review. A visible network mount in an early build exposed a duplicate server entry and a normal eject stalled in macOS. The eject completed after about 71 minutes without a force eject or restart. That stall remains a release blocker for unattended desktop deployment. [Later builds](https://github.com/mwufi/astra-fs/commit/7a6d572d2255d8cd630b0c1e43562bd20111ad33) hide the volume from the server list, keep the helper available during eject, refuse an overlapping mount and preserve warnings about unconfirmed saves. The isolated passing cases cannot establish that the kernel will always finish an eject promptly.

The Mac desktop fixture exercised four ways to create a Foundation bookmark and two ways to resolve it. All eight failed when the volume mounted directly over a bookmarked local folder. Build 7 keeps the parent on the local disk and mounts at [Astra FS → Files](FINDER.md). All eight combinations resolved before, during and after reconnect in a temporary tree and in a second isolated directory under the home folder. The tests checked the visible child, a regular document’s name, type, size and content, and access to a read-only revision. The Build 9 and Build 11 sidebar checks exercised the actual Favorite on a Mac after an upgrade. The installer is ad hoc signed. Notarization and runtime validation on Intel remain open.

On Linux, Blender 5.3.1 rendered the linked scene with Cycles CPU. All 4,096 pixels matched after selective checkout. In the [sequence check](BLENDER-SEQUENCE.md), the automatic scanner correctly flagged an unresolved sequence. An explicit manifest selected the late frames. Each of the three offline renders matched all 4,096 pixels and a missing or modified input failed preflight.

## 0.5.0 review build

The release checks use [one source revision](https://github.com/mwufi/astra-fs/commit/f44c79e9926030a20451203f421b5aaf9eb506cc). Use the [Mac guide](MAC.md) for a local trial or the [agent kit](AGENT-KIT.md) for a worker. The fixtures contain generated data. All counts below refer to this test environment.

### Independent Linux clients

On 28 December 2026, two x86-64 Boat guests built the same executable with Blood 0.0.25 and Ubuntu Clang 18.1.3. Each passed 21 release-mode native tests and 191 Python tests in 20 suites. Guest B also passed all 21 under ASan, UBSan and guard mode. Each guest performed 600 randomized filesystem operations against a reference tree. B completed another 10,000 and checked a cold restore. Standalone exercises included FUSE, Git, SQLite, termination after sync, full-disk recovery, lost commit replies and sparse reads through the S3 adapter.

In the two-client race A won and B returned conflict status 3. Both agreed on the winning, recovered and integrated commits. During a separate compatibility check on B, the private VersityGW 1.12.0 service returned 206 with exactly eight requested bytes, accepted one competing ref update, and returned 412 to the other writer, a duplicate create and a stale update. The [preflight](STORAGE-CHECK.md) used a separate scratch prefix on that temporary service.

The [two-peer report](benchmarks/boat-05.json) includes exact digests, immutable IDs, guest test counts and archive manifests. The second guest rebuilt Astra FS from a pinned FUSE mount of the complete source archive. That third build matched both independent executables byte for byte. The first guest tested and promoted the staged build, restored the mirror without storage credentials and verified its history. The second guest read back the approved binary. Both guests were stopped.

| Artifact | SHA-256 |
| --- | --- |
| Git archive | `c9a73748eddcf00ebea9e3d883c2cdb96a5fa80bb20135806b1c4d94fe44bff2` |
| Blood executable | `a2b9f1930dd125b7f0dd3c90a53b3f8566e4e3f5f56ce033ddf7d6ccb625e087` |
| Linux distribution | `1fe9a31927acfeb45a4b56df12272f881fa22cc4851598020cdfb6f5632ce235` |
| Python agent kit | `319bfa4436ee8a8ee233a8f0180319255e9ca963d84d3624d0790d77d336892c` |

A fresh, offline Ubuntu 24.04 container without Python, Blood or a C compiler verified the Linux manifest and ran the native demo. A separate container exercised the packaged CLI, gateway, backup, media and TLS tests. On the Mac the extracted agent kit cloned metadata, published the sample with its preview, repeated publication with zero additional payload and returned a link to 12.50 seconds. A separate viewer retrieved a one-MiB excerpt matching the source.

### Sparse checkout and recovery

| Workload | Verified result |
| --- | --- |
| [A](benchmarks/checkout-a-05.json) and [B](benchmarks/checkout-b-05.json) | Each ran 24 checkouts of the same 2,049-file fixture. Blood median cold / warm times were 65.23 / 46.30 ms on A and 87.68 / 73.61 ms on B. Cold means an empty application cache. The OS cache was left intact. |
| [Two adjacent files](benchmarks/sparse-05.json) | 8,192 payload bytes and 1,633 metadata bytes from a 3,153,920-byte pack. The direct unaligned probe on a separate 16 MiB file read one 131,072-byte verification frame. |
| [512 MiB asset](benchmarks/large-05.json) | A 4 KiB replacement, verification of both versions and exact cold restore under a 256 MiB address-space limit. Peak child RSS was 43,160 KiB. The replacement still scans the input file. |
| [100 proposals](benchmarks/exploration-05.json) | Twenty-five rounds of four concurrent proposals. The accepted tree restored correctly. All 75 rejected proposals were recoverable. |
| [Blender 5.3.1](benchmarks/render-05.json) | The engine from Boat ran under local x86-64 Linux emulation. Six input tests and a full vs. sparse render passed. Changing the source altered 1,695 pixels in the control. |
| [Three-frame Blender sequence](benchmarks/blender-sequence-05.json) | Six files selected and four omitted. Every pixel matched across 12,288 offline comparisons. Missing and mismatched final textures were rejected. |

### Desktop and service checks

On an Apple silicon Mac the universal installer passed disk-image, signature, executable architecture and archive checks. The local workspace, API, playback and Finder suites passed 16 tests. The Finder helper mounted a read-only snapshot and projected four links with zero content bytes during mounting and projection. Explicit reads then retrieved 4,096 asset bytes and 1,024 movie bytes. A saved local movie link still opened at 18 seconds after the app update.

Ten deployment checks and six TLS proxy checks passed on macOS with the reference gateway and on x86-64 Linux with Blood. With Caddy 2.9.1 and a temporary certificate, the CLI put two blocks, the viewer requested 101 bytes across their boundary, and revocation blocked the worker on both an open TLS connection and a new connection. Nine FFmpeg publisher tests and four media fixture tests also passed with the native Linux toolchain.

A [third disposable guest](benchmarks/cloud-video-release-05.json) repeated the [2.15 GB cloud trial](CLOUD-VIDEO.md) from this release. The verified cold frame at 145.84 seconds took three requests and 1,441,792 movie bytes. The preview displayed both requested frames and played 5.01 seconds in 5.34 wall seconds, receiving 1,184,546 bytes overall. Both branch histories passed offline recovery. The controller stopped the guest and a subsequent listing found no remaining Boat guests. **This fixture is silent.** It does not predict the access pattern of movies with interleaved audio.

### Scope

These results cover a trusted team, generated assets, one private network path and temporary disk-backed object storage. They do not establish production-provider durability, power-loss tolerance, isolation between untrusted customers, macOS notarization or execution on Intel hardware. The [rollout gates](ROADMAP.md#production-rollout-gates) document what to validate before broad deployment.

---

## Historical verification for Astra FS 0.4.0

**Two independent Boat machines passed the [extended lab](TEST-LAB.md) on 28 December 2026.** Both built the same Linux executable. A third build from a remote Astra FS mount matched them byte for byte. The controller stopped both disposable guests. A follow-up Boat listing found zero guests with this run’s label.

| Identity | Value |
| --- | --- |
| Public Git revision | [`7e77ca2a454559427cf2223e40091b29d3be1e64`](https://github.com/mwufi/astra-fs/commit/7e77ca2a454559427cf2223e40091b29d3be1e64) |
| Source archive SHA-256 | `bb335c03c7fc411551c08c9446a6ea262b58b25d0344b3937552ce933951dd91` |
| Linux x86-64 executable SHA-256 | `3725583d4ea89706f034400a75d1cd391db8341ac0ed66d8064180d3c3e4f32a` |
| Linux package SHA-256 | `6a454830535f8c37a7775b1ae16e5728e0ca2c88896381506f914929af0503ab` |
| Guest toolchain | Linux 7.0.0-44-generic, Blood 0.0.25, `BLOOD_CPU=generic`, Clang 18.1.3, GCC 13.3.0, Python 3.12.3 |

The [run report](benchmarks/boat-04.json) includes the immutable IDs, both peers’ outcomes, per-suite counts and large-file and coordination measurements. An earlier run at `7a3dbef` stopped before peer readback because SSH delivered diagnostics after a machine-readable result. The controller now captures the result separately on the guest. The Git revision identifies the tree exported with `git archive --format=tar`. The evidence and optional companion tools were added afterwards. The [package procedure](TEST-LAB.md#package-a-verified-linux-build) reproduced the same archive twice on the controller. To repeat the test with two billable guests, use the pinned revision with `python3 scripts/boat-lab.py --new 2 --extended --revision 7e77ca2a454559427cf2223e40091b29d3be1e64`.

### Two machines sharing a project

1. **Hold a stable input.** A kept a read-only mount open. B published a different header. A saw the new branch head while its open view and symlink still returned the original bytes.
2. **Race and recover.** Both replaced the header from the same base. A succeeded and B returned conflict 3. In a separate conflict A synced a writable overlay before B moved the branch. A’s clean unmount could not publish. A recovered the spool to `rescue`. Both clients verified the two sets of bytes and their parent IDs.
3. **Test before publishing.** Each guest proposed a directory, file and relative symlink. A integrated the exact proposal IDs with path grants on `review`. Both guests exported just the proposed directories and checked the data through the symlinks. A promoted the tested ID, rejected a stale retry and verified a local mirror. Both readers agreed on `a117703b7ffab94016c7784255443b6601348ff2d71e5811bbbe42b938069cae` after reading both pages of the change feed.
4. **Rebuild on Astra.** On a fresh prefix, A published all 118 files in the Git archive. B compared its mount to an independent copy, ran all 21 native tests and built the CLI with an empty initial environment. B proposed only a new `build/` directory containing the executable and checksums. A checked the complete tree and the executable against its own build, promoted that staged ID, mirrored all three commits and ran the restored CLI with no storage credentials. B verified the history and retrieved the released build with a sparse checkout.

The shared service was VersityGW 1.12.0 with disk storage on A and loopback-only SSH forwards to B. Both machines also tested independent local storage and Moto. This exercise used synthetic data and the project’s own source.

### Release checks

| Check | Result |
| --- | --- |
| Per machine | 21 native and 109 Python tests passed. These counts exclude standalone application and failure checks. |
| Native diagnostics on B | All 21 passed again in each of ASan, UBSan and guard mode. The linter reported advice and zero dead definitions. |
| Linux mounts | Kernel FUSE over a directory and a loopback S3 service, editor saves, rename flags, append, Git and SQLite rollback and WAL. Each machine compared 600 seeded edits with a plain directory. B compared 10,000 more. All cold checkouts matched. |
| Process and storage failures | A killed writer recovered its last synced namespace. A full private tmpfs preserved the acknowledged head. The HTTP fault tests covered dropped connections, service unavailability, timeouts, delays, intervening writes and lost acknowledgements. A successful promotion with a lost response was never replayed. |
| Tool access | MCP stdio with subtree and branch limits, competing edits, atomic batches and a separate cold S3 read. |
| Distribution | Extracted into two isolated Linux environments with networking disabled. Verified the checksum manifest and ran the demo on bare Ubuntu without Python or a compiler. A second environment compiled and executed the demos, repeated the sparse and 100-proposal fixtures, and ran the documented README, [workflow](WORKFLOWS.md) and [combined review](REVIEW.md) examples. |

### Read and publication costs

- The [guest A](benchmarks/checkout-a-04.json) and [guest B](benchmarks/checkout-b-04.json) fixtures each ran 24 local checkouts across Blood and Python, cold and warm. All 48 compared every file, compiled the 2,049-file project and printed `2154794671`. Median native cold and warm checkouts took 56.7 and 50.6 ms on A, 72.5 and 53.2 ms on B. Timings exclude compilation. The OS cache was left enabled.
- Both HTTP proxies observed one `Range: bytes=0-8191` pack request for two selected adjacent 4 KiB files. B’s directory-store fixture read 16,547 bytes in three logical GETs to export one 4 KiB file beside 32,768 unrelated files. A 4 KiB probe within a misaligned chunk used one 128 KiB verification frame.
- A published **512 MiB under a 256 MiB address-space limit** per CLI process, changed 4 KiB near the midpoint, checked both versions, verified history and matched a cold restore by SHA-256. Peak child RSS was 43,100 KiB. Replacement wrote 2,393,510 bytes and read 534,852,625 bytes at the origin to verify reused data. Deduplication saves writes here. The verification reads remain expensive.
- B ran 25 rounds of four concurrent alternatives. All 75 rejected candidates stayed recoverable in staging. The release store contained only the original and 25 accepted commits, and restored offline. Each in-store promotion used seven logical reads and one 64-byte conditional update in this fixture. Round 25 read 66,822 bytes for promotion and 1,734,226 bytes for a separate full-history mirror.

The [additional sparse task](TASKS.md) ran on local Linux with the same binary and the review branch’s companion scripts. The directory and loopback Moto versions rejected an over-budget checkout before creating the destination. They then predicted and measured four GETs for two files, detected a changed declared header in a clean path merge and restored the approved code and an omitted 8 MiB asset. The read-set, checkout planner and packaging suites contributed eight, six and three further tests respectively. These results are separate from the per-guest counts.

The [Blender measurements](ASSETS.md) used the exact Boat executable in a separate local Linux environment under x86-64 emulation. The directory and private gateway runs each checked 28 fresh mounts and four checkouts. A planned three-file checkout reproduced all 4,096 pixels offline. A [declared image sequence](BLENDER-SEQUENCE.md) reproduced all 12,288 pixels across three different frames. A local emulated build from the same source produced a different executable digest (`90a9dabff15298f89392b8e90a3ee170de6b6f0aac6174348f8b09f456508ca8`). It used the same Blood and Clang versions but a different GCC package revision. The exact cause is unresolved. Reproducibility here covers the two Boat machines and the rebuild on Astra. It does not extend to every compiler environment.

These checks establish the tested behavior for trusted writers. AWS S3, power loss, guest-disk loss, hostile tenants and live cross-mount coherence remain outside this proof. A successful sync checkpoints to the local spool. Remote publication requires a successful clean unmount. Keep independent backups. See the [roadmap](ROADMAP.md) for production release gates.

---

## Historical verification for Astra FS 0.3.0

**The pinned release passed on two independent Boat guests on 28 December 2026.** The strongest end-to-end check used Astra FS itself. Guest A published the 82-file source tree. Guest B mounted it from A’s S3 gateway, ran the native tests, rebuilt the CLI and proposed the executable with a checksum. A reviewed only the `build/` change, published it, mirrored the three-commit history and ran the restored binary without S3 credentials. B independently checked the result. Every rebuilt CLI matched the original bytes.

| Identity | Value |
| --- | --- |
| Tested Git revision | `c657f0d6db82e03f42d6ddc116da4e87de3037db` |
| Baseline | `754f8f58490f74b94b77578696c516031bc3bbf7` |
| Linux x86-64 executable SHA-256 | `1f783ce553caa758bc0ecf2d8b1f8e1842a1a6b699e263374d11f7bbed2d5d8c` |
| Linux package SHA-256 | `6a7d2bff008f001ebd827c1306b792fcb31a94d596418549fa454c1efdabbcff` |
| Environment | Ubuntu 24.04.4 LTS, Linux 7.0.0-44-generic, AMD EPYC, 4 shared vCPUs per guest |
| Toolchain | Blood 0.0.25, generic release target, Clang 18.1.3, GCC 13.3.0, Python 3.12.3 |

The [public source commit](https://github.com/mwufi/astra-fs/commit/fa3f8b77920d76253aa85329e9cd7e19c6fa72fa) has the identical Git tree as the tested local revision. Publication used GitHub’s no-reply identity. The original archive digest refers to the local revision.

The [machine-readable report](benchmarks/boat.json) records the source archive digest, binary identity, peer results, counters and test totals. The evidence was added after the tested revision. The [lab guide](TEST-LAB.md) describes the controller and its guest limits.

### What passed

- **Per guest** the baseline passed 19 native and 13 Python tests. The release passed 21 native and 86 Python tests plus the standalone kernel, HTTP, S3 and application checks below. Both builds came from the same verified Git archive. The release native suite also passed on B with each of `--asan`, `--ubsan` and `--guard`.
- **Two clients** used a separate disk-backed VersityGW 1.12.0 server on A through loopback and private SSH forwards. A pinned read-only mount kept its old bytes after B advanced the branch. Two conditional writers raced from a common head. A succeeded and B returned conflict 3. In a separate race B advanced the branch, A’s writable unmount failed as expected and A recovered its pending checkpoint to `rescue`. Both peers verified the two histories. They then published disjoint proposals and agreed on the integrated ID after a scoped batch, cursor paging and cold reads.
- **Failures** included a truncated source, a same-length file swap, corrupt or missing packs, a full private tmpfs, dropped uploads, a 503 response, SDK read timeout, delayed responses and a lost acknowledgement. The loopback HTTP proxy observed zero branch writes during preview, one for a two-proposal batch and no replay of the successful write whose response it dropped. An intervening writer between ETag read and PUT won. The unpublished candidate remained recoverable.
- **Agent access** covered real MCP stdio sessions, branch and subtree restrictions, stale edits, binary transfers and an independent cold checkout through Moto. Eight competing integration plans yielded exactly one complete winner.
- **Kernel behavior** covered editor saves, append, rename flags, symlinks, Git, SQLite rollback and WAL, forced process termination after sync, and recovery checksums. The release compared 600 seeded edits per guest and another 10,000 edits on B against an ordinary directory, including cold restoration of both revisions.
- **Distribution** used a fresh extraction of the packaged archive on A. File checksums, the native demo, the eight-workspace demo and the documented branch, integration and backup procedures passed.

### Coordination under contention

These are generated workspaces with eight concurrent workers on a directory store. Each worker checked out one directory and published a header and a note. The comparison includes review and integration. Workspace creation, independent verification and program compilation are outside the timed interval. Independent merges deliberately start with shared bases and retry stale attempts. A group publication checks the same proposal IDs, creates the same logical tree and moves its destination once.

| Workspaces | Trials | Independent merges | One reviewed batch | Verified commits per result | Compiled output |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 64 | 3 | 1.381 s | 0.185 s | 129 | 2,080 |
| 128 | 1 | 3.360 s | 0.664 s | 257 | 8,256 |

The 64-workspace row uses medians. The independent runs retried 418, 405 and 415 stale attempts. The 128-workspace trial used the demo’s internal exercise function to reach the plan limit. The public example accepts up to 64 workspaces. Each result retained all proposal commits. No benchmark result is a latency guarantee.

### Kernel mount performance

Each cell is the median of three trials with rotating order, a new mount, no application disk cache and the OS page cache left alone. The dense workload mounted a generated source tree, read the first file, compiled and executed a C program, and compared the entire tree. Sparse trials sampled 192 bytes at three positions in a 3 MiB asset. Time includes mounting and checks, excluding unmount. GETs and bytes are logical engine operations, including metadata.

| Backend and workload | Reader | First file | Total | GETs | Bytes read |
| --- | --- | ---: | ---: | ---: | ---: |
| [Local, 2,049 files](benchmarks/local-mounted.json) | Legacy processes | 74 ms | 4,468 ms | 12,306 | 84,447,824 |
| Local, 2,049 files | Persistent ranges | 72 ms | 393 ms | 4,110 | 16,987,368 |
| Local, 2,049 files | Pack prefetch | 62 ms | 391 ms | 18 | 16,987,368 |
| [S3 gateway, 49 files](benchmarks/gateway-mounted.json) | Legacy processes | 753 ms | 12,400 ms | 150 | 323,290 |
| S3 gateway, 49 files | Persistent ranges | 308 ms | 498 ms | 52 | 200,643 |
| S3 gateway, 49 files | Pack prefetch | 250 ms | 283 ms | 4 | 200,643 |
| S3 gateway, sparse | Persistent ranges | 208 ms | 216 ms | 7 | 456,584 |
| S3 gateway, sparse | Pack prefetch | 264 ms | 267 ms | 4 | 3,147,225 |

The dense gateway test ran on A against its loopback gateway. The dual-guest correctness test used the tunnel. The legacy control selected `--legacy-reader` in the same build. Its local dense run started 4,100 readers. Both persistent modes used one reader. Pack prefetch cut request counts but moved 6.9 times as many bytes on the sparse workload. Range reads remain the default.

### Checkout and large files

Each guest also ran 24 local Blood and Python checkouts with the [standard fixture](../scripts/build_fixture.py). All 48 restored and compared 2,049 files, compiled and printed `2154794671`. See the [guest A](benchmarks/checkout-a.json) and [guest B](benchmarks/checkout-b.json) trials.

Separate interleaved checks compared the two native builds directly. Each guest ran eight pairs with new caches and warm rechecks. The first sample suggested higher warm latency for the release. A second experiment ran 32 balanced, shuffled pairs on each guest using a dedicated prefetched cache per binary. Each warm sample made one origin GET and hit 14 cached objects. Every destination was freshly created, verified and compiled.

| Guest | Cold baseline / release | Warm baseline / release | Warm repeat baseline / release |
| --- | ---: | ---: | ---: |
| A | [56.9 / 56.0 ms](benchmarks/paired-a.json) | 44.0 / 53.8 ms | [63.9 / 66.5 ms](benchmarks/warm-a.json) |
| B | [57.7 / 56.0 ms](benchmarks/paired-b.json) | 46.0 / 50.5 ms | [59.2 / 57.6 ms](benchmarks/warm-b.json) |

The repeated results vary by guest and trial. They do not establish a consistent improvement in ordinary checkout. The large measured gains concern mounted workloads.

A separate local test on B published 512 MiB of deterministic input under a 256 MiB virtual address limit per CLI process. A 4 KiB change straddled the midpoint. The test checked sparse reads of both versions, verified the full history and compared the SHA-256 of a cold restore. Peak child RSS was about 42 MiB. The replacement wrote 2,393,510 bytes and read 534,852,624 origin bytes because it verified reused locators. Reducing this read cost for large edits remains open.

### Scope of the result

This lab exercised real Linux kernel mounts, local storage, Moto and a private disk-backed S3 service. It used generated fixtures and the project’s own source. It did not exercise an AWS bucket, a power cut, guest-disk loss, untrusted storage writers or continuous cross-machine coherence. Local syncs depend on the spool surviving. Some metadata operations after unlink can return `ESTALE`. The [roadmap](ROADMAP.md) lists the remaining production release gates.
