import AVFoundation
import Foundation

// Run through the same MovieSession used by the desktop. No user workspace,
// visible window or audible playback is involved.
@main
struct MovieSessionChecks {
    @MainActor
    static func main() async throws {
        let args = CommandLine.arguments
        guard args.count == 3, args[1].hasPrefix("http://127.0.0.1:"), let token = readLine() else {
            throw AstraError("Use test_movie_session.py")
        }
        let origin = try SessionOrigin(address: args[1], token: token)
        let tree = try await WorkspaceAPI(origin: origin).tree(args[2])
        guard let original = tree.entries.first(where: { $0.path == "clips/test.mp4" }),
              let preview = tree.preview(for: original), let size = original.size else {
            throw AstraError("Missing the synthetic fixture.")
        }
        let movie = MovieSession()
        movie.player.volume = 0
        movie.player.isMuted = true
        defer { movie.close() }
        var observations = [[String: Any]]()
        func record(_ event: String) {
            let sample = movie.usage
            observations.append(["event": event, "seconds": movie.current,
                                 "unique": sample.selected.unique, "received": movie.downloaded,
                                 "repeated": sample.repeated, "unverified": sample.unverified,
                                 "requests": sample.requests, "requested": sample.requested,
                                 "verified": sample.verified, "otherUnique": sample.otherUnique,
                                 "measuredSize": movie.measuredFile?.size ?? -1])
        }

        let limit = ContinuousClock.now + .seconds(35)
        func tick() async throws {
            try await Task.sleep(for: .milliseconds(125))
            movie.update()
            if let problem = movie.failure { throw AstraError(problem) }
            guard ContinuousClock.now < limit else { throw AstraError("Playback stopped advancing.") }
        }
        func settle() async throws {
            for _ in 0..<5 { try await tick() }
            while !movie.ready || movie.downloaded == 0 { try await tick() }
        }
        func start(_ file: RemoteFile, continuing: Bool) async throws -> AVPlayerItemVideoOutput {
            movie.open(origin, file, at: tree.commit, continuing: continuing)
            let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
            movie.player.currentItem!.add(output)
            try await settle()
            return output
        }
        func frame(_ second: Int, _ output: AVPlayerItemVideoOutput, seek: Bool = true) async throws {
            if seek { movie.seek(Double(second)) }
            let target = CMTime(value: Int64(second), timescale: 1)
            repeat { try await tick() } while abs(movie.current - target.seconds) > 0.01
                || !output.hasNewPixelBuffer(forItemTime: target)
            var display = CMTime.invalid
            guard output.copyPixelBuffer(forItemTime: target, itemTimeForDisplay: &display) != nil,
                  abs(display.seconds - target.seconds) < 0.001 else {
                throw AstraError("Wrong decoded frame.")
            }
        }

        let master = try await start(original, continuing: false)
        record("open")
        try await frame(38, master)
        record("cold seek")
        guard movie.downloaded < size / 8 else { throw AstraError("An initial seek pulled too much video.") }
        for _ in 0..<3 {
            try await frame(0, master)
            movie.player.play()
            while movie.current < 2 { try await tick() }
            movie.player.pause()
            try await settle()
            record("played")
            try await frame(38, master)
            record("seek")
        }
        try await settle()
        let held = movie.downloaded
        for _ in 0..<12 { try await tick() }
        guard movie.downloaded - held < 1 << 20 && movie.downloaded < size / 2 else {
            throw AstraError("Playback over-fetched interleaved audio.")
        }
        record("paused")
        let uniqueMaster = movie.usage.selected.unique
        let proxy = try await start(preview, continuing: true)
        try await frame(38, proxy, seek: false)
        try await settle()
        record("preview")
        guard movie.usage.selected.unique > 0 && movie.usage.selected.unique < uniqueMaster else {
            throw AstraError("The preview inherited master coverage.")
        }
        let revisited = try await start(original, continuing: true)
        try await frame(38, revisited, seek: false)
        try await settle()
        movie.close()
        record("returned")
        let closed = movie.usage
        movie.close()
        guard movie.usage == closed else { throw AstraError("Closing added duplicate traffic.") }
        guard movie.usage.selected.unique >= uniqueMaster && movie.usage.repeated > 0 else {
            throw AstraError("A repeated read across a quality switch was missed.")
        }
        let report: [String: Any] = ["original": size, "preview": preview.size!, "observations": observations]
        print(String(decoding: try JSONSerialization.data(withJSONObject: report), as: UTF8.self))
    }
}
