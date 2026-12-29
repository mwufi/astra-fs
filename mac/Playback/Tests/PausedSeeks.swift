import AVFoundation
import Foundation

// Headless AVPlayer using the desktop's real range loader. The Python harness
// supplies a pinned loopback URL, a synthetic token via stdin and 30 fps targets.
@main
@MainActor
struct PausedSeeks {
    private struct Failure: Error {
        let message: String
        init(_ message: String) { self.message = message }
    }

    static func main() async {
        do {
            try await run()
        } catch {
            fputs("Paused seek check failed: \(error)\n", stderr)
            exit(1)
        }
    }

    private static func run() async throws {
        let args = CommandLine.arguments
        guard args.count >= 4, let url = URL(string: args[1]), url.scheme == "http",
              url.host == "127.0.0.1", let size = Int64(args[2]), size > 0,
              let token = readLine() else { throw Failure("Use test_paused_seeks.py") }
        let targets = args[3].split(separator: ",").compactMap { Int64($0) }
        guard !targets.isEmpty else { throw Failure("Missing targets") }

        let video = AstraVideo(url: url, token: token, size: size, filename: "movie.mp4")
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
        let item = AVPlayerItem(asset: video.asset)
        item.add(output)
        item.preferredForwardBufferDuration = 2
        item.canUseNetworkResourcesForLiveStreamingWhilePaused = false
        let player = AVPlayer()
        player.isMuted = true
        player.automaticallyWaitsToMinimizeStalling = false
        func now() -> Double { ProcessInfo.processInfo.systemUptime }
        let start = now()
        player.replaceCurrentItem(with: item)
        // Keep the desktop's observations running even during seeks and holds.
        let updates = Task {
            while !Task.isCancelled {
                video.observe(duration: item.duration.seconds, position: player.currentTime().seconds,
                              playing: player.rate != 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate)
                try await Task.sleep(for: .milliseconds(250))
            }
        }
        defer {
            updates.cancel()
            player.replaceCurrentItem(with: nil)
            video.cancel()
        }

        var samples = [[String: Any]]()
        func record(_ phase: String, frame: Int64, since: Double) throws {
            let elapsed = (now() - since) * 1000
            guard player.rate == 0, player.timeControlStatus == .paused, item.status == .readyToPlay,
                  CMTimeCompare(player.currentTime(), CMTime(value: frame, timescale: 30)) == 0
            else { throw Failure("Player moved at \(phase), frame \(frame)") }
            let t = video.traffic
            samples.append(["phase": phase, "frame": frame, "ms": elapsed,
                            "requests": t.requests, "requested": t.requested, "received": t.received,
                            "verified": t.verified, "unique": t.unique, "repeated": t.repeated])
        }
        func hold(_ frame: Int64) async throws {
            // Account for trailing reads separately, then measure a full quiet interval.
            let settle = now()
            try await Task.sleep(for: .milliseconds(500))
            try record("settle", frame: frame, since: settle)
            let idle = now()
            try await Task.sleep(for: .seconds(2))
            try record("idle", frame: frame, since: idle)
        }

        while item.status == .unknown && now() - start < 8 {
            try await Task.sleep(for: .milliseconds(5))
        }
        try record("open", frame: 0, since: start)
        try await hold(0)
        for kind in [AVMediaType.video, .audio] {
            guard item.tracks.contains(where: { $0.isEnabled && $0.assetTrack?.mediaType == kind })
            else { throw Failure("Missing enabled \(kind.rawValue) track") }
        }
        for (index, frame) in targets.enumerated() {
            let target = CMTime(value: frame, timescale: 30)
            let began = now()
            video.beginSeek()
            guard await player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero)
            else { throw Failure("Seek interrupted at frame \(frame)") }
            while !output.hasNewPixelBuffer(forItemTime: target) {
                guard item.status == .readyToPlay, now() - began < 5
                else { throw Failure("No decoded frame \(frame)") }
                try await Task.sleep(for: .milliseconds(2))
            }
            var display = CMTime.invalid
            guard output.copyPixelBuffer(forItemTime: target, itemTimeForDisplay: &display) != nil,
                  display.isNumeric, CMTimeCompare(display, target) == 0
            else { throw Failure("Wrong decoded frame for \(frame)") }
            try record("seek", frame: frame, since: began)
            if index == 0 || index == targets.count - 1 { try await hold(frame) }
        }
        print(String(decoding: try JSONSerialization.data(withJSONObject: samples), as: UTF8.self))
    }
}
