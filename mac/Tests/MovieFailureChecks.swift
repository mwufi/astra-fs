import AVFoundation
import Foundation

@main
struct MovieFailureChecks {
    static func main() async {
        do {
            try await check()
        } catch {
            FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }

    @MainActor
    static func check() async throws {
        let args = CommandLine.arguments
        guard args.count == 3, let port = UInt16(args[1]), let size = Int64(args[2]) else {
            throw AstraError("Use test_movie_failure.py")
        }
        let origin = try SessionOrigin(address: "http://127.0.0.1:\(port)",
                                       token: "astra_v1_" + String(repeating: "1", count: 64))
        let file = RemoteFile(path: "movie.mp4", kind: "file", mtime: 0, mode: 0o600, size: size)
        let commit = String(repeating: "a", count: 64)
        let movie = MovieSession()
        defer { movie.close() }
        let deadline = ContinuousClock.now + .seconds(20)
        func tick() async throws {
            guard ContinuousClock.now < deadline else { throw AstraError("Timed out waiting for playback.") }
            try await Task.sleep(for: .milliseconds(250))
            movie.update()
        }
        func start(continuing: Bool) async throws {
            movie.open(origin, file, at: commit, continuing: continuing)
            movie.player.isMuted = true
            movie.player.volume = 0
            repeat {
                try await tick()
                if let problem = movie.failure { throw AstraError(problem) }
            } while !movie.ready
        }

        try await start(continuing: false)
        movie.player.play()
        while movie.current < 0.1 {
            try await tick()
            if let problem = movie.failure { throw AstraError(problem) }
        }
        guard movie.player.rate > 0, movie.usage.verified > 0 else {
            throw AstraError("Expected healthy playback before injecting the fault.")
        }
        // Arm the gateway only once playback is moving, regardless of initial read-ahead.
        let arm = URL(fileURLWithPath: "corrupt-next")
        try Data().write(to: arm, options: .withoutOverwriting)
        while FileManager.default.fileExists(atPath: arm.path) { try await tick() }
        // The gateway removes the marker just before sending the faulty response.
        for _ in 0..<4 where movie.failure == nil { try await tick() }
        let rejected = movie.usage.unverified
        guard rejected > 0, movie.failure != nil, !movie.ready, movie.player.rate == 0 else {
            throw AstraError("Bad range left failure=\(movie.failure ?? "nil"), ready=\(movie.ready), "
                             + "rate=\(movie.player.rate), rejected=\(rejected)")
        }
        let stopped = movie.player.currentTime().seconds
        try await tick()
        guard movie.failure != nil, !movie.ready, movie.player.rate == 0,
              abs(movie.player.currentTime().seconds - stopped) < 0.01 else {
            throw AstraError("Playback resumed after a terminal error.")
        }
        // A fresh loader must be able to recover through MoviePreview's retry action.
        try await start(continuing: true)
        movie.player.play()
        while movie.current < stopped + 0.1 {
            try await tick()
            if let problem = movie.failure { throw AstraError(problem) }
        }
        guard let source = movie.source, source.traffic.verified > 0 else {
            throw AstraError("Retry did not read a verified range.")
        }
        print(rejected)
    }
}
