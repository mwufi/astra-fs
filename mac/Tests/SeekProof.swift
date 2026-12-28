import AVFoundation
import Foundation

// Decode the signal row painted by scripts/media_lab/scene.py from the
// displayed pixel buffer. Accurate timestamps alone cannot prove frame identity.
@main
struct SeekProof {
    struct Source: Decodable {
        struct Sample: Decodable { let frame: Int; let name: String }
        let samples: [Sample]
        let file_bytes: Int64
        let fps: Int32
    }

    static func frameID(_ pixels: CVPixelBuffer) throws -> Int {
        guard CVPixelBufferGetWidth(pixels) == 1280, CVPixelBufferGetHeight(pixels) == 720,
              CVPixelBufferGetPlaneCount(pixels) == 2, CVPixelBufferLockBaseAddress(pixels, .readOnly) == kCVReturnSuccess
        else { throw AstraError("Unexpected video buffer.") }
        defer { CVPixelBufferUnlockBaseAddress(pixels, .readOnly) }
        guard let luma = CVPixelBufferGetBaseAddressOfPlane(pixels, 0)?.assumingMemoryBound(to: UInt8.self)
        else { throw AstraError("No luma plane.") }
        let stride = CVPixelBufferGetBytesPerRowOfPlane(pixels, 0)
        var frame = 0
        for bit in 0..<16 {
            var total = 0
            let center = 2 * (200 + bit * 16)
            for row in 672..<680 {
                for col in (center - 4)..<(center + 4) { total += Int(luma[row * stride + col]) }
            }
            guard total < 130 * 64 || total > 180 * 64 else { throw AstraError("Unclear frame marker.") }
            if total > 180 * 64 { frame |= 1 << bit }
        }
        return frame
    }

    @MainActor
    static func run() async throws {
        let args = CommandLine.arguments
        let usePreview = args.count == 6 && args[5] == "--preview"
        guard args.count == 5 || usePreview, let token = readLine() else {
            throw AstraError("Pass ORIGIN COMMIT PATH MANIFEST [--preview] and one token line on stdin.")
        }
        let proof = try JSONDecoder().decode(Source.self, from: Data(contentsOf: URL(fileURLWithPath: args[4])))
        let api = WorkspaceAPI(origin: try SessionOrigin(address: args[1], token: token))
        let tree = try await api.tree(args[2])
        guard let original = tree.entries.first(where: { $0.path == args[3] }), original.isVideo,
              original.size == proof.file_bytes, proof.fps == 25 else { throw AstraError("Unexpected file.") }
        guard let file = usePreview ? tree.preview(for: original) : original, let size = file.size else {
            throw AstraError("The published version has no matching preview.")
        }
        let movie = MovieSession()
        movie.open(api.origin, file, at: tree.commit)
        defer { movie.close() }
        guard let item = movie.player.currentItem, let source = movie.source else { throw AstraError("No asset.") }
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ])
        item.add(output)
        let start = ProcessInfo.processInfo.systemUptime
        func check() async throws {
            guard ProcessInfo.processInfo.systemUptime - start < 180, item.status != .failed else {
                throw AstraError("Player stalled or failed.")
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        while item.status == .unknown { try await check() }
        try await Task.sleep(for: .milliseconds(500))
        let opened = source.bytesReceived
        var seeks: [[String: Any]] = []
        for name in ["late", "middle"] {
            guard let sample = proof.samples.first(where: { $0.name == name }) else { throw AstraError("Missing reference.") }
            let target = CMTime(value: Int64(sample.frame), timescale: proof.fps)
            let then = ProcessInfo.processInfo.systemUptime
            let finished = await movie.player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero)
            guard finished else { throw AstraError("Seek was cancelled.") }
            while !output.hasNewPixelBuffer(forItemTime: target) { try await check() }
            var display = CMTime.invalid
            guard let pixels = output.copyPixelBuffer(forItemTime: target, itemTimeForDisplay: &display),
                  abs(display.seconds - target.seconds) < 0.001 else { throw AstraError("Incorrect display time.") }
            let decoded = try frameID(pixels)
            guard decoded == sample.frame else { throw AstraError("Decoded frame \(decoded), expected \(sample.frame).") }
            seeks.append(["name": name, "frame": decoded, "seconds": display.seconds,
                          "elapsed": ProcessInfo.processInfo.systemUptime - then, "bytesReceived": source.bytesReceived])
        }
        let position = movie.player.currentTime().seconds
        let then = ProcessInfo.processInfo.systemUptime
        let interval = min(usePreview ? 5.0 : 1.0, (item.duration.seconds - position) * 0.5)
        guard interval > 0 else { throw AstraError("Insufficient video to play.") }
        var restarts = 0
        var last = position
        var lastAdvance = then
        var longestPause = 0.0
        movie.player.play()
        while movie.player.currentTime().seconds < position + interval {
            try await check()
            let now = ProcessInfo.processInfo.systemUptime
            if movie.player.currentTime().seconds > last {
                longestPause = max(longestPause, now - lastAdvance)
                lastAdvance = now
                last = movie.player.currentTime().seconds
            }
            if movie.player.rate == 0 && !item.isPlaybackBufferEmpty {
                restarts += 1
                movie.player.play()
            }
        }
        movie.player.pause()
        let advanced = movie.player.currentTime().seconds - position
        let elapsed = ProcessInfo.processInfo.systemUptime - then
        guard advanced >= interval else { throw AstraError("Player did not advance.") }
        movie.close()
        let result: [String: Any] = [
            "size": size, "quality": usePreview ? "preview" : "original", "openBytes": opened,
            "seeks": seeks, "playedSeconds": advanced, "restarts": restarts, "maxPause": longestPause,
            "playbackElapsed": elapsed, "bytesReceived": source.bytesReceived
        ]
        print(String(decoding: try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]), as: UTF8.self))
    }

    static func main() async {
        do { try await run() }
        catch {
            FileHandle.standardError.write(Data(("Seek proof failed. " + error.localizedDescription + "\n").utf8))
            exit(1)
        }
    }
}
