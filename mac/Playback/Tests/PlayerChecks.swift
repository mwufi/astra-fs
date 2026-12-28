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
        try await Task.sleep(for: .seconds(2))
        precondition(player.currentTime().seconds > 15)
        print("AVPlayer opened at \(opened) bytes, sought at \(sought), played at \(video.bytesReceived)")
    }
}
