# Why an early picture can precede playback by four seconds

In this synthetic 0.7.2 baseline, AVFoundation read small AAC samples well ahead of video. The single HTTP slot spent **4.092 of 4.167 seconds** fetching and verifying ranges before the playhead moved. The loader first deferred a request **after** movement began.

## What changed the wait

Each row starts a fresh muted player and loopback gateway. Times start at `play()`, after the item became ready. The first picture is the first available pixel buffer. Movement is the first positive media time. [Recorded runs and counters](av-startup-072.json)

| Added delay per GET | Control | First picture | Movement | Verified bytes by movement |
|---:|---|---:|---:|---:|
| 0 ms | Traced | 0.1 ms | 0.191 s | 26,360,239 |
| 40 ms | Traced | 89 ms | 2.308 s | 24,263,087 |
| 80 ms | Traced | 176 ms | 4.167 s | 23,738,799 |
| 80 ms | Repeat | 177 ms | 4.201 s | 23,738,799 |
| 80 ms | Loader without tracing | 177 ms | 4.245 s | 23,738,799 |
| 80 ms | No progress updates to loader | 174 ms | 4.169 s | 23,738,799 |
| 80 ms | AAC index hidden before open | 88 ms | 0.709 s | 3,291,567 |

In the first 80 ms trace, the first video request began before play. All 37 subsequent video requests before movement found their bytes cached. The last finished at 0.966 s, covering video through presentation time 1.2 s. The next 3.2 seconds of sample reads were all audio.

The 317 completed AAC requests covered 306 distinct packets through 6.485 s, only 104,323 bytes of audio. Their misses triggered **46 verified ranges totaling 23,330,816 bytes**. Those ranges also supplied interleaved video. The first loader deferral at 4.599 s came too late to explain startup. At four seconds of media time, 39,991,727 of 72,104,367 bytes had been verified, including read-ahead.

## Replay on a Mac

Use a checkout with commit `ae12dee` available locally, Swift 6 in Swift 5 mode, Python 3, FFmpeg with libx264 and AAC, and FFprobe. Run from the repository root.

```sh
python3 -IB docs/benchmarks/av-startup-072.py
```

The [driver](av-startup-072.py) compiles temporary copies of the pinned loader with and without event logging. It generates one 20-second, 30 fps H.264/AAC MP4 with a tail index. The [gateway](../../mac/Playback/Tests/test_playback.py) sleeps once per GET. The audio control changes the audio track box type from `trak` to `free` in a private memory map. All media bytes, interleaving, offsets and file size stay fixed. The [headless player](av-startup-072.swift) reports progress about every 250 ms and polls movement about every 10 ms. Each run ends at four seconds of media time or fails after a timeout.

The JSON counts completed sample requests matched to FFprobe packet boundaries. `latest_pts` lists video then audio in seconds. Each verified GET is attributed to its triggering sample. Slot time runs from task submission through verification, clipped to the startup window. The recorded JSON also includes observations from the original, more detailed cache trace.

A separate replay with FFmpeg 7.1.1 produced a 73,068,672-byte file. Movement began at 0.205, 2.557 and 4.433 seconds with 0, 40 and 80 ms of delay, respectively. Hiding the AAC index at 80 ms yielded 0.693 seconds.

These runs used Apple silicon, macOS 27.3.1 and Swift 6.4.4. Encoder versions, scheduling, layout and attached video consumers affect the numbers. The controls isolate AAC demand and per-request latency on this fixture. They do not establish AVFoundation’s internal startup rule or predict other media, network conditions or interactive app behavior.
