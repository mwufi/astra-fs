import AVFoundation
import Foundation

@main
struct PlaybackLatencyChecks {
    @MainActor
    static func main() async {
        do {
            let report = try await measure()
            print(String(decoding: try JSONSerialization.data(withJSONObject: report), as: UTF8.self))
        } catch {
            FileHandle.standardError.write(Data("Playback check failed: \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }

    @MainActor
    static func measure() async throws -> [String: Any] {
        let args = CommandLine.arguments
        guard args.count == 3, let port = UInt16(args[1]), let size = Int64(args[2]), size > 0 else {
            throw AstraError("Use test_playback_latency.py")
        }
        let origin = try SessionOrigin(address: "http://127.0.0.1:\(port)",
                                       token: "astra_v1_" + String(repeating: "1", count: 64))
        let file = RemoteFile(path: "movie.mp4", kind: "file", mtime: 0, mode: 0o600, size: size)
        let movie = MovieSession()
        defer { movie.close() }
        func now() -> Double { ProcessInfo.processInfo.systemUptime }
        let opened = now()
        movie.open(origin, file, at: String(repeating: "a", count: 64))
        movie.player.isMuted = true
        movie.player.volume = 0
        guard let item = movie.player.currentItem, let source = movie.source else {
            throw AstraError("Could not open the fixture.")
        }
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
        item.add(output)

        // Keep MoviePreview's 250 ms loader feedback cadence. Sample the timebase
        // independently so the probe doesn't change the read-ahead policy.
        func update() throws {
            movie.update()
            if let problem = movie.failure { throw AstraError(problem) }
        }
        func sample(_ position: Double, _ elapsed: Double) -> [String: Any] {
            let t = source.traffic
            return ["playhead_s": position, "after_play_s": elapsed, "requests": t.requests,
                    "requested_bytes": t.requested, "received_bytes": t.received,
                    "verified_bytes": t.verified, "unique_bytes": t.unique]
        }
        try update()
        while !movie.ready {
            guard now() - opened < 30 else { throw AstraError("Open timed out.") }
            try await Task.sleep(for: .milliseconds(250))
            try update()
        }
        let start = movie.player.currentTime().seconds
        guard start.isFinite, abs(start) < 0.01, abs(movie.duration - 20) < 0.1 else {
            throw AstraError("Expected a 20 second movie starting at zero.")
        }
        let atPlay = source.traffic.received
        let play = now()
        movie.player.play()
        var nextUpdate = play + 0.25
        var high = start, lastAdvance = play, freeze = 0.0
        var first: [String: Any]?
        while true {
            try await Task.sleep(for: .milliseconds(20))
            if now() >= nextUpdate {
                try update()
                nextUpdate = now() + 0.25
            }
            let position = movie.player.currentTime().seconds
            let time = now()
            guard time - play < 45 else {
                throw AstraError("Timed out at \(position)s, received \(source.traffic.received) bytes.")
            }
            guard position.isFinite, position > high else { continue }
            if first == nil {
                first = sample(position, time - play)
            } else {
                // Charge stationary time between advances. Subtract actual
                // media progress so a delayed poll alone can't count as a stall.
                freeze = max(freeze, time - lastAdvance - (position - high))
            }
            high = position
            lastAdvance = time
            if position - start >= 5, let first {
                let end = sample(position, time - play)
                movie.player.pause()
                return ["open_to_play_s": play - opened, "bytes_before_play": atPlay,
                        "first_move": first, "five_seconds": end, "max_freeze_s": freeze]
            }
        }
    }
}
