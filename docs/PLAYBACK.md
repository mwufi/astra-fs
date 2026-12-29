# Native video range playback

Build the [playback sources](../mac/Playback/Sources) with the app in Swift 5 language mode for macOS 14 or later. Construct and retain one `AstraVideo` on the main actor for each open movie. AVFoundation keeps a [weak delegate reference](https://developer.apple.com/documentation/avfoundation/avassetresourceloader/setdelegate(_:queue:)). Retaining just the asset loses the loader.

```swift
let video = AstraVideo(url: pinnedURL, token: token, size: size, filename: filename)
let item = AVPlayerItem(asset: video.asset)
item.preferredForwardBufferDuration = 2
let player = AVPlayer(playerItem: item)
player.automaticallyWaitsToMinimizeStalling = false

// While playing, report progress about every 250 ms, including paused updates.
video.observe(duration: item.duration.seconds, position: player.currentTime().seconds,
              playing: player.rate != 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate)
// Call video.beginSeek() immediately before an explicit seek.
// Sample video.traffic when updating the transfer meter.
// When closing or switching files, stop the old player and discard its loader.
player.pause()
player.replaceCurrentItem(with: nil)
video.cancel()
```

Use a trusted gateway's pre-encoded `/v1/file?ref=<64 lowercase hex digits>&path=<relative path>` URL, the byte size from that commit's index, a filename with a recognized movie extension and a raw bearer token. For example, encode a literal plus sign in the path as `%2B`. Use HTTPS except on `127.0.0.1`, `[::1]` or `localhost`. Invalid inputs fail when AVFoundation requests the resource. Initialization makes no network request.

## Decode proof

Build the [command-line proof](../mac/Playback/Proof/PlaybackProof.swift) separately. It reads one token line from a pipe or redirected standard input. Pass the URL, size and one or more times in seconds as arguments. Run the following from the checkout root with `pinned_url`, `size` and `seconds` set and `ASTRA_TOKEN_FILE` pointing to the [private viewer token file](GATEWAY-AUTH.md).

```sh
mkdir -p test-results/playback
swiftc -swift-version 5 -target "$(uname -m)-apple-macosx14.0" \
  mac/Playback/Sources/*.swift mac/Playback/Proof/PlaybackProof.swift \
  -o test-results/playback/playback-proof
test-results/playback/playback-proof "$pinned_url" "$size" "$seconds" \
  < "$ASTRA_TOKEN_FILE" > test-results/playback/frames.json
```

The proof requests frames sequentially with [AVAssetImageGenerator](https://developer.apple.com/documentation/avfoundation/creating-images-from-a-video-asset) and zero tolerance on both sides. It reports requested and actual times, thumbnail dimensions, the mean RGB of the center 8 × 8 pixels, a SHA-256 digest of the thumbnail's RGBA bytes and cumulative body bytes received. Thumbnails fit within 640 × 640. The digest helps compare repeated decodes on one machine. For the [media lab](MEDIA-LAB.md), use the sample times from the manifest and pass the result to its verifier with `--playback`.

## How reads work

The asset sees a unique private URL with a movie extension. The delegate accepts only that URL. AVFoundation's [reference restrictions](https://developer.apple.com/documentation/avfoundation/avurlassetreferencerestrictionskey) disallow external media references. The bearer header goes only on requests for the supplied gateway URL. An ephemeral session disables the URL cache, cookie store and credential store and [refuses HTTP redirects](https://developer.apple.com/documentation/foundation/urlsessiontaskdelegate/urlsession(_:task:willperformhttpredirection:newrequest:completionhandler:)).

The [resource loader delegate](https://developer.apple.com/documentation/avfoundation/avassetresourceloaderdelegate) reports the UTI, pinned length and byte-range support. It sets [isEntireLengthAvailableOnDemand](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingcontentinformationrequest/isentirelengthavailableondemand) because the gateway can serve any byte in the completed object. This matters even for a paused player. In a control run with this flag off, AVPlayer read the full 13,790,169-byte test movie before playback despite a two-second buffer preference. With the flag on, it requested individual metadata and sample reads. This mode assumes responsive random access. A slow origin can stall playback, especially with [automatic waiting disabled](https://developer.apple.com/documentation/avfoundation/avplayer/automaticallywaitstominimizestalling).

- The loader manages up to 16 queued requests on a private serial queue. It aligns reads to 128 KiB pages, reducing the page size for files below 2 MiB. A large sample can batch up to eight pages in one GET. The limit is **1 MiB per response** and **64 MiB of recently used pages** per active video, allocated as needed. Repeated adjacent misses can fetch four pages ahead. During sustained playback of small adjacent samples at higher bitrates, the loader can overlap two requests of up to eight pages each after pinning the ETag. It stops at the next cached page. AVFoundation manages its own buffers separately.
- Each [data request](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingdatarequest) receives only its requested slice, starting at its current offset. For [requests through EOF](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingdatarequest/requestsalldatatoendofresource), the loader uses the pinned size and continues in bounded increments until completion, cancellation or failure. It never schedules a background download. A tiny file, a large sample, a long keyframe interval or a series of seeks can still require much or all of the media.
- The loader [checks headers before accepting the body](https://developer.apple.com/documentation/foundation/urlsessiondatadelegate/urlsession(_:datatask:didreceive:completionhandler:)). It requires a single identity-encoded [206 response](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.3.7) with exact offsets, total size, body length and a strong ETag. The first valid range pins that ETag. Subsequent requests send `If-Match` and verify the same tag. The loader requires `X-Astra-Commit` and the range’s `X-Astra-SHA256` from the [gateway](../bridges/cloud/http.py). It buffers each response until the length and [SHA-256](https://developer.apple.com/documentation/cryptokit/sha256) check pass. A malformed or failed transfer fails the asset. Open a new instance to retry. The gateway remains the trusted source for the bytes.

## Private R2 playback

In [six alternating pairs](benchmarks/r2-mac-paired.json) a fresh Mac client sought to frame 3,646 of a silent 2.15 GB MP4 on private R2. The two builds read the same 1,572,864 bytes of pack data and 755,094 bytes of metadata. The native reader joined physically adjacent uncached ranges and verified the constituent frames. Pack GETs fell from 12 to 3. The median seek and decode time after connection and metadata loading fell from 1.630 to 0.563 seconds. Both the reader and the socket transport changed between builds. Remote cache state was uncontrolled.

![Six pairs of late frame decodes](benchmarks/r2-mac-paired.svg)

The app's information button separates **requested** ranges, **received** response bytes, **verified** data and the unique offsets covered by each representation. The complete preview total can exceed the file size. A replay can receive the same ranges twice, and an interrupted response can deliver bytes before verification. Reporting coverage as the fraction of unique verified bytes prevents repeated reads from inflating the progress bar. In the paired trial the player received and verified 1,441,792 bytes. The workspace meter includes the storage requests that supplied them. [Interpreting R2 traffic](PRIVATE-R2.md#what-consumes-bandwidth-and-space)

## Interleaved audio

An AAC sample can be a few hundred bytes surrounded by much larger video samples. AVPlayer can request those small samples far ahead of playback. Fetching an entire page per miss used to pull in a whole movie, then discard those pages before the video decoder needed them. The desktop now reports playhead progress and holds sequences of small, distant requests while larger samples catch up. It estimates six seconds of data at the average bitrate. A jump, a stall, or loss of player updates releases the restriction. These are heuristics. Different containers, rates, playback software and seeks can still move an entire file or more. The [agent publisher](VIDEO-PUBLISH.md) also groups audio packets in its optional preview.

Run `python3 -IB mac/Tests/test_movie_session.py` to generate a 54-second movie with noise in its AAC track, publish it and its preview, and use the desktop's actual MovieSession. The player is muted. The test verifies seeks against decoded frames, exercises three replays, switches quality twice and compares counts against the gateway's recorded range union. In [one measured run](benchmarks/av-session-051.json) a cold seek to 38 seconds received 578,641 of 91,280,465 original bytes. Returning from the preview produced 578,641 bytes of repeated reads, shown separately.

The [Build 11 app trace](benchmarks/mac-06-build11.json) used a new 91,278,563-byte test movie. The counter reached 576,739 bytes on the first seek to 0:38. Playing for about two seconds brought it to 8,834,275 bytes. Two more plays of that segment added zero. Switching to the viewing copy added 262,144 bytes and switching back fetched 576,739 original bytes again. The final 9,673,158 bytes matched the local gateway. The file size measures one version. The transfer total includes repeated requests and data for both versions.

## Regular files in macOS

Run `python3 -IB mac/Drive/test_media_apps.py --mount` on a test Mac with Xcode, FFmpeg, libx264 and AAC. It creates a 54-second H.264/AAC movie with the same settings as the desktop test, publishes it to a disposable local gateway and removes the input copy. A separate [Swift program](../mac/Drive/MediaReader.swift) receives a regular file path on a read-only volume. Its process has no gateway token and uses the system media frameworks directly. The harness compares the decoded luma at 38 seconds with FFmpeg, plays two seconds while muted, then mounts again for a Quick Look thumbnail. It checks each drive counter against the gateway trace.

Across [three runs on Apple silicon](benchmarks/mac-readers-06.json), each movie was about 91.3 MB. The first two rows below are cumulative. The third starts from an independent mount.

| Task | File data received |
| --- | ---: |
| Open the MP4 in AVPlayer and decode the frame at 0:38 | 451,538 to 456,059 bytes |
| Continue playing until 0:40 | 7,136,210 to 7,140,731 bytes |
| Generate a 480 × 270 Quick Look thumbnail | 320,466 to 456,059 bytes |

On [Build 11](benchmarks/mac-06-build11.json), the mounted reader opened a separate 91,289,444-byte movie. It read 456,548 bytes through the same seek. Playback through 0:40 brought the total to 7,141,220 bytes. Quick Look read 456,548 bytes on a fresh mount. The player’s frame matched the reference luma digest. The gateway recorded 7,597,768 bytes in 59 ranges across these two mounts.

These local measurements show what these clients requested for this particular encoding. OS versions, media indexes, keyframe spacing, extra tracks, network conditions and active previews can all change the result. The [separate 2.15 GB cloud trial](CLOUD-VIDEO.md#mounted-file-and-cross-machine-edit) used a different encoding and a mounted AVAssetReader.

## Cancellation and accounting

AVFoundation can supersede a seek before it cancels the corresponding resource request. The delegate removes cancelled requests and cancels their active HTTP task, keeping the slot until the task completes. Late responses cannot finish a different request. Explicit `video.cancel()` is terminal and idempotent. It clears the cache, fails outstanding live requests and invalidates the session. Already delivered frames can still be held by a player or generator. Detach the old player item and ignore obsolete UI completions when switching movies.

`bytesReceived` counts body bytes delivered to this loader by URLSession, including partial transfers and repeats. Cache hits, rejected headers, transport overhead and origin-side reads are excluded. The counter freezes on explicit cancellation. [URLSession cancellation](https://developer.apple.com/documentation/foundation/urlsessiontask/cancel()) can race with a server write or a queued callback, so the gateway's count of bytes handed to the transport may be higher.

The progress bar is the union of verified byte offsets in the selected quality, including read-ahead and pages later evicted. A range adds coverage only after the complete response passes all integrity checks. Received bytes accumulate across quality switches and retries in one preview. Repeated bytes count verified overlap within each representation. Partial or rejected data stays separate. In a settled session, received equals unique original bytes plus unique preview bytes plus repeats and unverified bytes. The meter omits storage-layer reads such as S3 verification pages.

## Reproduce the loopback checks

Run `python3 mac/Playback/Tests/test_playback.py` on a Mac with Xcode command-line tools, Python 3 and FFmpeg with libx264. The script builds both Swift tools under `test-results/playback/`, generates temporary silent H.264 movies and serves them from an ephemeral IPv4 loopback port. It uses only a synthetic fixture credential.

One run on Apple silicon with macOS 27.3.1 and Swift 6.4.4 in Swift 5 mode gave these cumulative counts for the 80-second, 13,790,169-byte movie with its index at EOF. Each tool opened a fresh asset.

| Tool and operation | Body bytes received |
| --- | ---: |
| AVPlayer after a paused open | 158,681 |
| AVPlayer after exact seeks to 45, 70 and 14 seconds | 682,969 |
| AVPlayer after two more seconds of playback | 1,207,257 |
| Image generator after a cold seek to 67.5 seconds | 289,753 |
| Image generator after further seeks to 2, 34 and 67.5 seconds | 551,897 |

The four image requests used five GETs. The repeated frame had the same digest and required zero additional bytes. A second fast-start movie had individual frames larger than 1 MiB. Those frames decoded across multiple responses, with the largest GET exactly 1,048,576 bytes. The tests also interrupt a partial response after 4,096 bytes, supersede a slow seek, reject invalid inputs before network access and inject bad statuses, headers, truncated data and corruption.

In a separate loopback run on the media lab's 32 MiB target (40,096,886-byte output), a cold seek to 2.64 seconds received 1,441,792 bytes. Seeking next to 0, 1.36 and 2.68 seconds brought the total to 7,197,814 bytes across 12 GETs. All four timestamps matched the source manifest. The largest center RGB difference was three levels per channel. Counts depend on the encoding, requested times, decoder and cancellation timing.
