# From an agent’s render to a single frame on macOS

**Decision.** Use content-addressed snapshots backed by a directory or object storage. Let workers work by path and commit, let Finder open ordinary files, and let a native player decide which byte ranges decode a frame. Generate an optional second encode where the movie was rendered. A server never needs the Mac’s filesystem, and a worker never needs bucket credentials.

## What each layer can guarantee

| Approach | Useful capability | Boundary for a 2 GB movie |
| --- | --- | --- |
| [Git sparse checkout](https://git-scm.com/docs/git-sparse-checkout) and [partial clone](https://git-scm.com/docs/partial-clone) | Select paths and defer blobs until needed | Selecting the movie can still require the full blob. Neither interface maps a timestamp to decoded samples. |
| [Apple File Provider partial content](https://developer.apple.com/documentation/fileprovider/nsfileproviderpartialcontentfetching) | A provider can supply parts of a file for POSIX reads | Apple documents whole-file requests for cloning or coordinated reads. A Finder preview or an unrelated application controls its own read pattern. |
| [FSKit](https://developer.apple.com/documentation/fskit) | A packaged user-space filesystem module can implement filesystem operations | A richer writable volume would need a separate extension and tests for caching, writeback, atomic saves, interrupted sync, compatible OS releases and application behavior. |
| [HTTP Range](https://www.rfc-editor.org/rfc/rfc9110.html#section-14) and [S3 GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html) | Read part of an immutable object | S3 supports one span per GET. A gateway maps file positions to verified storage frames. Each request may touch more storage bytes than it returns. |
| [AVFoundation resource loading](https://developer.apple.com/documentation/avfoundation/avassetresourceloaderdelegate) | The system decoder requests the metadata and coded samples it needs | A requested time may depend on earlier frames. The cache, keyframe spacing and available bandwidth affect what is transferred. |

### Finder and direct viewing

The [live Finder drive](../FINDER.md) now exposes original files over a private local NFS socket. A mounted movie has its original extension and size. An editor can request any range. The earlier [Finder bridge](../FINDER-WEBDAV.md) mounted one read-only version using macOS WebDAV on loopback. In that legacy implementation, movies and files over 8 MiB became short documents. The open handler resolves only a valid generated path under the active mount. It does not read an arbitrary document or make connections specified in it. This prevents Finder from fetching the underlying large movie merely to inspect its thumbnail. It does not make the entire volume safe from small-file hydration. Other desktop apps can still download ordinary small files they open.

The [player](../PLAYBACK.md) passes a private URL to AVFoundation. Its loader supplies the known length, byte-range support and [on-demand availability](https://developer.apple.com/documentation/avfoundation/avassetresourceloadingcontentinformationrequest/isentirelengthavailableondemand). In a paused-open control with that last flag disabled, AVPlayer fetched the entire 13.8 MB fixture. A small forward-buffer preference alone was insufficient. The shipping loader rejects a whole-file response, redirect, changed commit, missing or weak validator, missing checksum, mismatched byte count or bad digest before delivering that range to the decoder.

### Why offer two video qualities

A late seek and continuous playback have different bandwidth requirements. The original lab movie carries roughly 118 megabits per second of H.264 picture data. A cold late frame took about 1.44 MB of movie bytes. The first remote experiment needed 7.53 wall seconds to play one second from the middle. No filesystem can sustain original-quality playback over a path whose useful throughput is below the file’s sustained bitrate.

The [worker-side encoder](../VIDEO-PUBLISH.md) asks FFmpeg for frequent [keyframes](https://ffmpeg.org/ffmpeg.html#Advanced-Video-options) and an index at the beginning using [faststart](https://ffmpeg.org/ffmpeg-formats.html#Fragmentation). It preserves the finished original and writes a separate MP4 for review. The client chooses a companion only when the current version contains the expected path derived from the source chunk list. It names the selected quality and still offers the source. This relies on a trustworthy publisher. A separate preview is lossy, may differ in color, and costs CPU, upload bandwidth and retained storage.

A single lower-bandwidth file works with the same pinned API, without running an encoder on the gateway. An adaptive rendition ladder would improve a wider range of networks at the cost of additional stored outputs and playlist handling. Measure stalls on real connections before choosing more encodes.

### How to check the promise

1. Pin the commit in the worker and preserve the source SHA-256. Replaying publication should add zero bytes to the original upload.
2. Verify a full independent restore on the server. Restart the reader so the first Mac access is cold. Keep full validation traffic separate from playback measurements.
3. Check a decoded frame beyond the 2 GiB byte boundary against the source timestamp and visual markers. Count request lengths at both ends. A progress bar reaching the requested time is insufficient.
4. Repeat the seek on the viewing copy, verify frame identity and observe the time to play a segment. Verify the original remains reachable and a new version cannot reuse the wrong preview.
5. Record [results](../CLOUD-VIDEO.md) with explicit units. Track object-store traffic, gateway payload, player receipts, playback time and disk use separately. Protocol and TLS overhead do not appear in the payload counters.

For other large working sets, see [sparse workspaces](SPARSE.md), [chunk retrieval](CHUNKS.md) and [Blender dependencies](BLENDER.md). A missing library or texture is an input-selection problem. Reading one frame from a monolithic, possibly compressed asset also depends on its file format and the consuming application.
