import AVFoundation
import Foundation

func trace(_ event: String, _ a: Int64 = 0, _ b: Int64 = 0) {
    print(DispatchTime.now().uptimeNanoseconds, event, a, b)
}

@main struct StartupProbe {
    @MainActor static func main() async throws {
        let args = CommandLine.arguments
        let video = AstraVideo(url: URL(string: args[1])!, token: readLine()!,
                               size: Int64(args[2])!, filename: "movie.mp4")
        let player = AVPlayer()
        player.volume = 0
        player.isMuted = true
        let item = AVPlayerItem(asset: video.asset)
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: nil)
        item.add(output)
        item.preferredForwardBufferDuration = 2
        item.canUseNetworkResourcesForLiveStreamingWhilePaused = false
        player.automaticallyWaitsToMinimizeStalling = false
        player.replaceCurrentItem(with: item)

        @MainActor func observe() {
            if args.contains("unobserved") { return }
            video.observe(duration: item.duration.seconds, position: player.currentTime().seconds,
                          playing: player.rate != 0 || player.timeControlStatus == .waitingToPlayAtSpecifiedRate)
        }
        let rate = player.observe(\.rate, options: [.initial, .new]) { _, _ in
            Task { @MainActor in observe() }
        }
        defer {
            rate.invalidate()
            player.pause()
            player.replaceCurrentItem(with: nil)
            video.cancel()
        }
        var started = false, moved = false, decoded = false
        var next = ContinuousClock.now
        let limit = next + .seconds(25)
        while ContinuousClock.now < limit {
            if item.status == .failed || player.status == .failed { break }
            if ContinuousClock.now >= next {
                observe()
                next = .now + .milliseconds(250)
            }
            if !started && item.status == .readyToPlay {
                started = true
                observe()
                trace("play")
                player.play()
            }
            let time = player.currentTime()
            if started && !decoded && output.hasNewPixelBuffer(forItemTime: time),
               output.copyPixelBuffer(forItemTime: time, itemTimeForDisplay: nil) != nil {
                decoded = true
                trace("picture")
            }
            if !moved && started && time.seconds > 0 {
                trace("first", video.traffic.unique)
                moved = true
            }
            if moved && decoded && time.seconds >= 4 {
                trace("stop", video.traffic.unique)
                return
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw URLError(.timedOut)
    }
}
