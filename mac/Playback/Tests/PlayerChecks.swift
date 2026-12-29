import AVFoundation
import Foundation

@main
struct PlayerChecks {
    @MainActor
    static func main() async throws {
        let args = CommandLine.arguments
        let video = AstraVideo(url: URL(string: args[1])!, token: readLine()!,
                               size: Int64(args[2])!, filename: "sample.mp4")
        precondition(video.bytesReceived == 0)
        precondition(video.asset.url.scheme == "astra-video" && video.asset.url.query == nil)
        switch args[3] {
        case "ranges":
            checkRanges()
        case "cancel":
            try await cancelPartialRead(video)
        case "play":
            try await play(video)
        case "supersede":
            try await play(video, supersede: true)
        default:
            fatalError("Unknown player check")
        }
    }

    private static func checkRanges() {
        let master = URL(string: "https://example.invalid/master")!
        let preview = URL(string: "https://example.invalid/preview")!
        var first = VideoTraffic()
        first.request(0..<100)
        first.receive(100)
        first.verify(0..<100)
        first.request(100..<200)
        first.receive(25)
        precondition(first.unique == 100 && first.unverified == 25 && first.repeated == 0)
        var history = VideoHistory()
        history.finish(master, first)
        var proxy = VideoTraffic()
        proxy.request(0..<100)
        proxy.receive(100)
        proxy.verify(0..<100)
        let switched = history.reading(preview, proxy)
        precondition(switched.received == 225 && switched.selected.unique == 100 && switched.repeated == 0)
        precondition(switched.requested == 300 && switched.requests == 3)
        precondition(switched.verified == 200 && switched.otherUnique == 100)
        history.finish(preview, proxy)
        var replay = VideoTraffic()
        let ranges: [Range<Int64>] = [20..<120, 50..<100, 4_300_000_000..<4_300_000_020]
        for range in ranges {
            replay.request(range)
            replay.receive(range.count)
            replay.verify(range)
        }
        let returned = history.reading(master, replay)
        precondition(returned.selected.unique == 140 && returned.repeated == 130)
        precondition(returned.received == 395 && returned.unverified == 25)
        precondition(returned.requested == 470 && returned.requests == 6 && returned.verified == 370)
        precondition(returned.otherUnique == 100)
        precondition(history.reading(master, replay) == returned)

        // Reproduce a large session total with ranges alone, without media or network I/O.
        var large = VideoTraffic()
        for pass in 0...9 {
            let end: Int64 = pass == 9 ? 21_300_000 : 90_800_000
            var start: Int64 = 0
            while start < end {
                let range = start..<min(start + (1 << 20), end)
                large.request(range)
                large.receive(range.count)
                large.verify(range)
                start = range.upperBound
            }
        }
        let sample = VideoHistory().reading(master, large)
        precondition(sample.requests == 804 && sample.requested == 838_500_000)
        precondition(sample.received == 838_500_000 && sample.verified == sample.received)
        precondition(sample.selected.unique == 90_800_000 && sample.repeated == 747_700_000)
        precondition(sample.unverified == 0 && sample.otherUnique == 0)

        let page: Int64 = 128 << 10
        var pages = VideoPages(size: page * 20, budget: Int(page * 8))
        var ahead = VideoReadAhead()
        let body = Data(repeating: 31, count: Int(page * 8))
        pages.insert(0..<(page * 8), body: body)
        precondition(pages.cached(10..<15) == Data(repeating: 31, count: 5))
        pages.insert((page * 8)..<(page * 9), body: Data(repeating: 7, count: Int(page)))
        precondition(pages.byteCount == Int(page * 8))
        precondition(pages.cached(0..<1) != nil && pages.cached(page..<(page + 1)) == nil)
        precondition(pages.missing(page..<(page * 7), ahead: &ahead) == page..<(page * 2))
        precondition(pages.cached((page * 8)..<(page * 8 + 1)) == Data([7]))
        pages.removeAll()
        precondition(pages.byteCount == 0)

        let size: Int64 = 90 << 20
        func delayed(_ now: TimeInterval) -> Bool {
            ahead.shouldDefer(offset: 30 << 20, size: size, pageSize: page, now: now)
        }
        precondition(!ahead.observe(0..<8192))
        precondition(!ahead.observe(300_000..<300_400))
        precondition(ahead.observe(355_000..<355_400))
        precondition(!delayed(0))
        ahead.update(duration: 54, position: 0, playing: true, size: size, now: 1)
        precondition(delayed(1.1) && !delayed(1.6))
        ahead.update(duration: 54, position: 1, playing: false, size: size, now: 2)
        precondition(delayed(2.2) && !delayed(3.1))
        ahead.seek()
        precondition(!delayed(2.5))
        checkScrubbing()
        print("Coverage, quality switches, bounded eviction, stalled playback and paused seeks passed")
    }

    private static func checkScrubbing() {
        let size: Int64 = 2 << 30
        let pages = VideoPages(size: size)
        let page = pages.pageSize
        for enabled in [false, true] {
            var ahead = VideoReadAhead(adaptiveScrub: enabled)
            func progress(_ position: Double, playing: Bool = false) {
                ahead.update(duration: 128, position: position, playing: playing, size: size, now: 1)
            }
            func fetch(_ index: Int64, count: Int64 = 1) -> Int64 {
                let demand = (index * page)..<((index + count) * page)
                let range = pages.missing(demand, ahead: &ahead)
                precondition(range.lowerBound == demand.lowerBound)
                ahead.completed(range)
                return Int64(range.count) / page
            }
            func burst(_ first: Int64, expected: Int64) {
                for i in 0..<3 { precondition(fetch(first + Int64(i)) == 1) }
                precondition(fetch(first + 3) == expected)
            }

            ahead.seek() // No player observations, e.g. a thumbnail generator.
            burst(0, expected: 4)
            progress(0)
            burst(100, expected: 4) // Paused startup alone is not a seek.
            ahead.seek()
            burst(200, expected: enabled ? 3 : 4)
            precondition(fetch(ahead.sequentialEnd! / page) == 4) // Still paused, now continuous.
            precondition(fetch(ahead.sequentialEnd! / page, count: 9) == 8)
            burst(250, expected: 4) // A new run alone cannot re-arm the smaller burst.
            progress(10) // Built-in AVPlayerView seeks can skip beginSeek().
            burst(300, expected: enabled ? 3 : 4)
            ahead.seek()
            for i in 0..<3 { precondition(fetch(350 + Int64(i)) == 1) }
            progress(10, playing: true)
            precondition(fetch(353) == 4)
            ahead.seek()
            burst(400, expected: 4)
        }
    }

    @MainActor
    private static func cancelPartialRead(_ video: AstraVideo) async throws {
        let generator = AVAssetImageGenerator(asset: video.asset)
        let decode = Task { try await generator.image(at: .zero) }
        // The fixture holds the rest of the first response until after cancellation.
        while video.bytesReceived == 0 { try await Task.sleep(for: .milliseconds(5)) }
        video.cancel()
        video.cancel()
        let partial = video.bytesReceived
        if case .success = await decode.result {
            fatalError("Cancelled request produced a frame")
        }
        try await Task.sleep(for: .milliseconds(650))
        precondition(partial == 4096 && video.bytesReceived == partial)
        precondition(video.traffic.requests == 1 && video.traffic.requested == 131_072)
        precondition(video.traffic.unverified == 4096 && video.traffic.unique == 0 && video.traffic.repeated == 0)
        print("Cancelled at \(partial) bytes")
    }

    @MainActor
    private static func play(_ video: AstraVideo, supersede: Bool = false) async throws {
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
        let item = AVPlayerItem(asset: video.asset)
        item.add(output)
        item.preferredForwardBufferDuration = 2
        let player = AVPlayer(playerItem: item)
        player.automaticallyWaitsToMinimizeStalling = false
        defer {
            player.pause()
            player.replaceCurrentItem(with: nil)
            video.cancel()
        }

        while item.status == .unknown { try await Task.sleep(for: .milliseconds(10)) }
        precondition(item.status == .readyToPlay)
        try await Task.sleep(for: .milliseconds(750))
        let opened = video.bytesReceived
        video.observe(duration: item.duration.seconds, position: 0, playing: false)
        var earlier: Task<Bool, Never>?
        if supersede {
            earlier = Task {
                await player.seek(to: CMTime(value: 55, timescale: 1),
                                  toleranceBefore: .zero, toleranceAfter: .zero)
            }
            while video.bytesReceived == opened { try await Task.sleep(for: .milliseconds(5)) }
            precondition(video.bytesReceived - opened == 4096)
        }
        for seconds in supersede ? [14] : [45, 70, 14] {
            video.beginSeek()
            let target = CMTime(value: Int64(seconds), timescale: 1)
            let done = await player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero)
            precondition(done)
            var display = CMTime.invalid
            while !output.hasNewPixelBuffer(forItemTime: target) {
                try await Task.sleep(for: .milliseconds(10))
            }
            let frame = output.copyPixelBuffer(forItemTime: target, itemTimeForDisplay: &display)
            precondition(frame != nil && abs(display.seconds - target.seconds) < 0.001)
        }
        if let earlier {
            let finished = await earlier.value
            try await Task.sleep(for: .milliseconds(650))
            precondition(!finished && player.currentTime().seconds == 14)
            print("Superseded a partial seek and displayed 14 seconds")
            return
        }
        let sought = video.bytesReceived
        player.play()
        video.observe(duration: item.duration.seconds, position: player.currentTime().seconds, playing: true)
        try await Task.sleep(for: .seconds(2))
        precondition(player.currentTime().seconds > 15)
        print("AVPlayer opened at \(opened) bytes, sought at \(sought), played at \(video.bytesReceived)")
    }
}
