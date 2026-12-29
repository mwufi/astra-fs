# A 2.15 GB render, a remote seek and a cold restore

A worker on a disposable x86-64 Linux [Boat guest](TEST-LAB.md) generated a real H.264 movie and published it on a new branch. A Mac opened the remote file through a private tunnel and displayed a frame 145.84 seconds into the original after receiving **2,097,152 video bytes**. The complete original was **2,154,238,612 bytes**. The only full-file copies in the cloud test were on the guest.

[Install the Mac app](MAC.md) · [Publish a video](VIDEO-PUBLISH.md) · [Range loader](PLAYBACK.md) · [Design and alternatives](research/MAC-STREAMING.md)

## Mounted file and cross-machine edit

### Build 11 handoff

The [Build 11 media worker](benchmarks/media-06-build11.json) published a 2,154,238,612-byte indexed MP4 and an 18,748,194-byte viewing copy. The Mac mounted a writable branch without reading file contents. An independent AVAssetReader opened the movie by its normal path. The drive fetched 20 ranges totaling **2,560,660 bytes**, or **0.119%** of the original. It decoded frame 3,646 at 145.84 seconds of 145.96 seconds in 2.16 seconds.

| Separate Astra player runs | Original | Viewing copy |
| --- | ---: | ---: |
| Video payload received through that late frame | 2,097,152 bytes | 267,042 bytes |
| Playback progress after seeking to the middle | 1.01 s | 5.01 s |
| Wall time while playing | 5.59 s | 5.15 s |

The late seek worked at both qualities. The original stalled during sustained playback. On this connection the compact version played near real time. Each measurement starts with its own reader. Cumulative received bytes exclude transport overhead and depend on the player, media layout and cancellations.

The Mac changed 12 bytes near the end of the original on a disposable branch. Linux verified the change and the Mac restored the old bytes. Each save uploaded 12 payload bytes. The two saves together triggered two pack reads and two pack writes at the gateway, totaling 1,715,016 bytes in each direction. No whole-file requests occurred on the mounted and callback path.

A [File Provider callback](FINDER-LOCATIONS.md) validated a 4,096-byte page at offset 2,151,862,272. This test did not register a Finder domain. The Mac and Linux client exchanged, renamed, edited and deleted a note. The worker verified all 14 commits and matched the full restored MP4 against its source hash. A separate offline backup test restored two branches, three commits and 746 packs. The guest stopped after verification.

### Build 10 handoff

The [build 10 run](benchmarks/media-06-build10.json) used the same source archive and native executable as the [journal recovery run](RESULTS.md#build-10-with-sparse-restart-recovery). The worker generated 2,154,238,612 bytes of indexed H.264 and an 18,748,194-byte viewing copy. Mounting took no file payload. A normal file URL opened frame 3,646 at 145.84 seconds of 145.96 seconds in 3.20 seconds. The reader fetched 20 ranges totaling 2,560,660 bytes, or 0.119% of the original.

The Astra app separately used 2,097,152 original bytes or 267,042 preview bytes through the late seek. During the playback check the original advanced 1.00 seconds in 4.86 seconds and the preview advanced 5.01 seconds in 5.39 seconds. These are independent client measurements. The gateway can send bytes that the client cancels before consuming.

The Mac sent a 12-byte patch with no further file reads. The gateway verified and rewrote 857,508 bytes. The worker checked the change and the complete file hash after restoration. The File Provider callback verified 4,096 bytes at offset 2,151,862,272 without registering a system domain. Clients exchanged a note, renamed it twice with new contents and verified deletion. The mounted and callback phases made no whole-file requests. Native verification covered 14 commits. A separate offline restore checked two branches and three commits.

### Build 9 handoff

The [test at 4e7b10c](benchmarks/media-06-build9.json) used the same Git archive and Blood executable as the [three-client test](RESULTS.md#build-9-with-real-finder-files). The MP4 was 2,154,238,612 bytes. Mounting the writable branch used zero file data. A standalone AVAssetReader opened the file by path, decoded frame 3,646 at 145.84 seconds of 145.96 seconds and matched the source luma. That took 3.63 seconds and 20 reads totaling 2,560,660 bytes, or 0.119% of the original.

The Mac changed 12 bytes near the end of the movie. The gateway received 12 bytes and rebuilt 857,508 bytes. The worker checked that change. The Mac then restored the original bytes. The clients exchanged a note and tested two successive renames with new contents. The [File Provider prototype](FINDER-LOCATIONS.md) and [CLI](CLOUD-CLI.md) each performed one conditional rename and replacement. The mounted volume saw the new names and contents. The worker confirmed the final deletion.

A File Provider callback requested a single byte near the end of the movie and verified the resulting 4,096-byte aligned page at offset 2,151,862,272 against the worker’s digest. This check ran without registering the extension in Finder. The mounted drive and callback phase used 30 ranges and zero full-file requests. Blood verified all 14 commits on Linux. The guest hashed the complete restored movie and matched the original. An earlier offline restore verified both source branches and three commits without the remote store.

| Astra app measurement | Original | Viewing copy |
| --- | ---: | ---: |
| Received through the late seek | 2,097,152 bytes | 267,042 bytes |
| Playback progress | 1.01 s | 5.01 s |
| Elapsed while playing | 5.75 s | 5.26 s |

The original stalled during playback. Use the worker’s compact copy for sustained viewing on slower links. The direct image-generator test separately decoded the late frame after 1,441,792 bytes. Each measurement starts from its own reader. Counts exclude transport overhead.

### Earlier mounted run

The [0.6 lab](https://github.com/mwufi/astra-fs/commit/a862203c73852883deb709289f334ffc7eed9b4d) opened `Movies/Tide.mp4` through the [native Mac volume](FINDER.md). A standalone AVFoundation process received only a local file URL. It had no gateway credential, transfer client or custom resource loader. The Linux guest held both the original video and the S3-compatible store. [The recorded measurements](benchmarks/media-06.json) include the source hash, decoded frame and separate client and server counters.

| Operation | Observed result |
| --- | --- |
| Mount the branch | Zero file-content bytes. Listing metadata and transport overhead are separate. |
| Open the mounted MP4 and seek to 145.84 s of 145.96 s | Frame 3,646 at 1280 × 720 in 3.63 s. The drive retrieved 2,560,660 bytes across 20 reads, about 0.119% of the source. |
| Write 12 bytes near the end of the file on a disposable branch | The Mac sent 12 bytes of patch payload. The gateway read and wrote 857,508 bytes each. The Linux peer checked the edited bytes. |
| Restore the bytes and exchange a note | The Linux client synchronized small files, renamed a note, and observed a Mac deletion. The drive run recorded two patches, zero full-file reads, and 43 bytes of upload payload. |
| Check integrity on the guest | Native history verification passed on 12 commits. Reading the restored movie in full on Linux produced the same SHA-256 as the source. A separate offline restore covered two branches and three commits before the edits. |

The same run tested the Astra player. It displayed the late frame after 2,097,152 bytes of the original or 267,042 bytes of the viewing copy. Playback on the original stalled, advancing 1.01 seconds in 6.10 seconds. The preview advanced 5.00 seconds in 5.41 seconds. A successful seek does not guarantee smooth playback on a particular connection. A separate application may choose to read the entire file. All the data in this run was synthetic and the guest was stopped.

### Repeat on the same revision as the live mounts

A [second trial](benchmarks/media-06-final.json) on [0e18013](https://github.com/mwufi/astra-fs/commit/0e18013f02ad00051facab1cc054231842392683) reproduced the same source digest, frame, 20 range requests, 2,560,660 bytes and 12-byte patch payload. The standalone reader took 3.35 seconds to decode the requested frame from the mounted file. The drive completed all edits and checks with zero whole-file reads. The guest independently read the restored source and verified the twelve-commit history.

The direct range loader decoded the same frame in three requests totaling 1,441,792 bytes. The Astra player reached that frame after 2,097,152 bytes on the original and 267,042 on the viewing copy. Playback advanced 1.01 seconds in 6.95 seconds on the original and 5.01 seconds in 5.18 seconds on the viewing copy. These numbers count video payload. Headers, encryption and retransmission can add network traffic. Both trials used a silent movie. A file with interleaved audio can have a different access pattern.

## Test setup

```text
Boat guest                                                 macOS
render → scoped Python client → private gateway  ← ranges →  Astra FS
                                     ↓                       ↳ AVFoundation
                                Blood engine                 ↳ mounted MP4
                                     ↓
                       VersityGW on disposable storage
```

The gateway owned the storage credentials. The separate agent process had a short-lived grant to fork and publish to `media` under `Movies`. It created a metadata-only clone, published the source and replayed its acknowledgement. The viewer received a read-only token. This setup tests the clients and data path. It does not isolate an untrusted worker from an administrator on the same host. On a real deployment, keep the worker on a separate machine.

[Tide](MEDIA-LAB.md) is a generated, silent 1280 × 720 movie at 25 fps. Individual frames carry a binary pattern of lights. The Mac proof decodes the marker from the player’s displayed image and compares it against the source frame number. A separate image-generator proof compares a color sample and an exact requested time. The byte position of the late sample exceeds the 2 GiB boundary. The guest verifies history, restores the original on a cold path, compares it byte for byte, and records SHA-256. A fresh reader starts before the Mac test.

## Initial direct playback with the earlier Finder helper

The [first successful media lab](https://github.com/mwufi/astra-fs/commit/2584356b9a96983d6621c6cf5ea54437f2ff98e9) used Blood 0.0.25 and VersityGW 1.12.0. The original SHA-256 was `1361e26cd44fb61dfb1cde3b9b2f1ae9fa14f5fc4ed4b27f74b36f056c7e508b`. This run had no lower-bitrate copy.

| Measurement | Body bytes received | Result |
| --- | ---: | --- |
| Cold image generator, 145.84 s | 1,441,792 | Three 206 responses, 0.067% of the file |
| AVPlayer, paused open | 786,432 | No full-file request |
| Same player, jump to 145.84 s | 2,097,152 | Frame 3,646 displayed |
| Same player, jump to 72.96 s | 5,242,880 | Frame 1,824 displayed |
| Same player, one second of playback | 17,006,017 | 7.53 seconds of wall time |
| Separate manual app open, jump to 145.84 s | 2,097,152 | Decoded frame and byte counter visible |
| Separate open through Finder, jump to 72.96 s | 3,932,160 | Finder opened the small link in Astra |

Rows for the same player show cumulative counts. Each separate open starts with a fresh loader. The large original has a picture bitrate near 118 Mbps, well above the sustained throughput observed through this tunnel. The direct seek worked, but playback stalled. That result motivated the optional viewing copy.

The gateway meter counts verified media payload handed to HTTP. The Mac reports video bytes delivered by URLSession, including partial and repeated transfers. A viewer can cancel after the gateway has prepared the full response, so bytes received may be smaller. Both counts exclude protocol overhead, branch and metadata queries, and data fetched by the engine to verify storage frames. The test never counts the guest’s restore as Mac traffic.

## Two qualities and an offline restore

The [second run](https://github.com/mwufi/astra-fs/commit/5f332326ca755a638f44a8b95efa1001c06c2273) used the same source SHA-256. The worker replayed the upload and published a compact MP4 in a second commit. The meter recorded **2,172,986,806 upload bytes** in total, exactly one original and one 18,748,194-byte preview. The replay added zero payload. The gateway started a fresh reader before playback.

| Check | Original video bytes received | Preview video bytes received |
| --- | ---: | ---: |
| Paused open | 786,432 | 131,072 |
| Seek to 145.84 s, verify frame 3,646 | 2,097,152 | 267,042 |
| Seek to 72.96 s, verify frame 1,824 | 5,242,880 | 529,186 |
| Play from that position | 17,006,017 after 1.01 s | 1,184,546 after 5.01 s |

Each column is one AVPlayer session with cumulative counts. The original took 7.05 wall seconds for that playback interval, with a 6.04-second pause. **The preview played five seconds in 5.19 wall seconds with no restarts.** Its longest observed pause was 0.19 seconds. Opening, seeking twice and playing that segment used 0.055% of the source size. A separate cold image-generator request at 145.84 seconds again received 1,441,792 bytes in three partial responses.

A separate pass used the [installed universal Mac app](https://github.com/mwufi/astra-fs/commit/cb15c36e564f1339451e2a47da90abf65f2fb37b) on Apple silicon. From empty `main`, opening the agent link to the pinned movie on `media` at 72.96 seconds received 393,216 video bytes. Selecting **Original** kept the timestamp and brought the counter to 4,325,376. Jumping to 145.84 brought it to 5,636,096. Switching back to **Preview** preserved the playhead at 145.84 and brought it to 5,903,138. **Return to latest** restored the empty main view. These are readings from the app. The automated checks above independently inspect frame pixels.

The [offline restore](BACKUPS.md) recovered two branches and three commits into a fresh directory. The vault contained 746 packs and three pages, with 2,174,503,526 object bytes in total. The recovered workspace passed native audit and a full hash comparison of the movie without access to the object store. The disposable guest was stopped. The [measurements](benchmarks/cloud-video-05.json) include the exact source and engine digests, transport counts and timings. The largest gateway media response across all sessions in this run was 786,432 bytes.

## Reproduce

For a local rehearsal with a generated movie, FFmpeg, Xcode and a disposable mount, run `python3 -IB mac/Drive/test_handoff.py --mount`. The rehearsal uses the reference gateway. It checks the restored file on the same test machine after recording the seek traffic.

The current `--drive` run also exercises the [File Provider callbacks](FINDER-LOCATIONS.md) without registering a system domain. A one-byte request at the late keyframe returns its aligned page. The controller checks that page against a SHA-256 digest calculated by the producer. The callback test client edits and renames a small note. A folder client verifies the reply and runs `push --move-from` to publish a response. The controller checks that each name and content change is one revision, observes the result on the native mount and removes the test note.

From a clean trusted checkout on a Mac with the [Boat prerequisites](TEST-LAB.md), Xcode command-line tools and Python 3.10+, run the following. **This starts one billable disposable guest** with a one-hour lifetime, no inherited controller credentials, no public listener and no snapshots. The lab stops its guest on exit. Check `boat list` after interruptions.

```sh
python3 scripts/boat-media-lab.py --revision "$(git rev-parse HEAD)" --new 1 --recovery --drive
```

The controller checks the Git archive, builds Blood, installs FFmpeg in the guest, and compares source, stored and restored data. It asks the worker to publish both files, then seeks in each from macOS. With `--recovery` it also [backs up both branches](BACKUPS.md), restores to a fresh directory without storage credentials, audits with Blood and hashes the full movie from that local copy. The extra verification needs space for two more copies in the disposable guest.

Use `--mib 64` for a shorter smoke test. It does not establish behavior across 2 GiB. Add `--inspect 300` to try the desktop app during a five-minute private inspection interval. The controller prints a loopback address, temporary token file location and agent link. Choose the file in the app, open the link with ⌘L, and eject and disconnect before the guest stops. Create the indicated `finish` marker to end the interval early. Only the controller's temporary directory holds the viewer token. Do not publish private lab logs.

The controller stores `summary.json` and individual proofs in its own directory under `test-results/`. The large run requires a cold late decode below 1% of the file, two original seeks plus playback below 10%, individual responses at most 1 MiB and no whole-file response. The preview must display the same two frame IDs, play five seconds within 6.25 seconds, and transfer less than 1% of the original. These are regression thresholds for this fixture and network. A different codec, keyframe interval, file size or network changes the result.

This lab validates a disposable, disk-backed S3-compatible service. It does not demonstrate availability, billing, quotas or durability for a production provider. Authenticate to your private gateway for persistent storage. The operator must arrange independent backups and test a restore.
