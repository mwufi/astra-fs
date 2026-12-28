# Native video range playback

Build [AstraVideo.swift](../mac/Playback/Sources/AstraVideo.swift) with the app in Swift 5 language mode for macOS 14 or later. Construct and retain one `AstraVideo` on the main actor for each open movie. AVFoundation keeps a [weak delegate reference](https://developer.apple.com/documentation/avfoundation/avassetresourceloader/setdelegate(_:queue:)). Retaining just the asset loses the loader.

```swift
let video = AstraVideo(url: pinnedURL, token: token, size: size, filename: filename)
let item = AVPlayerItem(asset: video.asset)
item.preferredForwardBufferDuration = 2
let player = AVPlayer(playerItem: item)
player.automaticallyWaitsToMinimizeStalling = false

// Sample video.bytesReceived when updating transfer statistics.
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

- The loader services up to 16 queued requests plus one active transfer on a private serial queue. It aligns reads to 128 KiB pages, reducing the page size for files below 2 MiB. A large sample can batch up to eight pages in one GET. The limit is **1 MiB per response** and **1 MiB of recently used ranges** in memory per video. AVFoundation manages its own buffers separately.
- Each [data request](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingdatarequest) receives only its requested slice, starting at its current offset. For [requests through EOF](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingdatarequest/requestsalldatatoendofresource), the loader uses the pinned size and continues in bounded increments until completion, cancellation or failure. It never schedules a background download. A tiny file, a large sample, a long keyframe interval or a series of seeks can still require much or all of the media.
- The loader [checks headers before accepting the body](https://developer.apple.com/documentation/foundation/urlsessiondatadelegate/urlsession(_:datatask:didreceive:completionhandler:)). It requires a single identity-encoded [206 response](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.3.7) with exact offsets, total size, body length and a strong ETag. The first valid range pins that ETag. Subsequent requests send `If-Match` and verify the same tag. The loader checks `X-Astra-Commit` and the range's `X-Astra-SHA256` when supplied by the [gateway](../bridges/cloud/http.py). It buffers each response until the length and any [SHA-256](https://developer.apple.com/documentation/cryptokit/sha256) check pass. A malformed or failed transfer fails the asset. Open a new instance to retry. The gateway remains the trusted source for the bytes.

## Cancellation and accounting

AVFoundation can supersede a seek before it cancels the corresponding resource request. The delegate removes cancelled requests and cancels their active HTTP task, keeping the slot until the task completes. Late responses cannot finish a different request. Explicit `video.cancel()` is terminal and idempotent. It clears the cache, fails outstanding live requests and invalidates the session. Already delivered frames can still be held by a player or generator. Detach the old player item and ignore obsolete UI completions when switching movies.

`bytesReceived` counts body bytes delivered to this loader by URLSession, including partial transfers and repeats. Cache hits, rejected headers, transport overhead and origin-side reads are excluded. The counter freezes on explicit cancellation. [URLSession cancellation](https://developer.apple.com/documentation/foundation/urlsessiontask/cancel()) can race with a server write or a queued callback, so the gateway's count of bytes handed to the transport may be higher.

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
