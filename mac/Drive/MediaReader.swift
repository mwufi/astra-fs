import AVFoundation
import CryptoKit
import Foundation
import QuickLookThumbnailing

// Use only the ordinary URL of the synthetic file. The harness records gateway
// traffic independently after each line emitted by this process.
@main
struct MediaReader {
    enum Failure: Error { case arguments, thumbnail, player, frame }

    static func luma(_ pixels: CVPixelBuffer) throws -> String {
        guard CVPixelBufferGetPixelFormatType(pixels) == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
              CVPixelBufferGetPlaneCount(pixels) == 2,
              CVPixelBufferLockBaseAddress(pixels, .readOnly) == kCVReturnSuccess else {
            throw Failure.frame
        }
        defer { CVPixelBufferUnlockBaseAddress(pixels, .readOnly) }
        guard let start = CVPixelBufferGetBaseAddressOfPlane(pixels, 0) else { throw Failure.frame }
        var hash = SHA256()
        for y in 0..<CVPixelBufferGetHeight(pixels) {
            hash.update(bufferPointer: UnsafeRawBufferPointer(
                start: start + y * CVPixelBufferGetBytesPerRowOfPlane(pixels, 0),
                count: CVPixelBufferGetWidth(pixels)
            ))
        }
        return hash.finalize().map { String(format: "%02x", $0) }.joined()
    }

    static func record(_ values: [String: Any]) throws {
        let data = try JSONSerialization.data(withJSONObject: values, options: [.sortedKeys])
        FileHandle.standardOutput.write(data + Data([10]))
    }

    @MainActor
    static func check() async throws {
        guard CommandLine.arguments.count == 3,
              ["thumbnail", "player"].contains(CommandLine.arguments[2]) else {
            throw Failure.arguments
        }
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        if CommandLine.arguments[2] == "thumbnail" {
            let request = QLThumbnailGenerator.Request(
                fileAt: url, size: CGSize(width: 480, height: 480), scale: 1, representationTypes: .thumbnail
            )
            let result = try await QLThumbnailGenerator.shared.generateBestRepresentation(for: request)
            guard result.type == .thumbnail else { throw Failure.thumbnail }
            try record(["event": "thumbnail", "width": result.cgImage.width, "height": result.cgImage.height])
            return
        }
        let asset = AVURLAsset(url: url, options: [
            AVURLAssetReferenceRestrictionsKey: AVAssetReferenceRestrictions.forbidAll.rawValue
        ])
        let item = AVPlayerItem(asset: asset)
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ])
        item.add(output)
        let player = AVPlayer(playerItem: item)
        player.isMuted = true
        defer {
            player.pause()
            player.replaceCurrentItem(with: nil)
        }
        while item.status == .unknown { try await Task.sleep(for: .milliseconds(10)) }
        guard item.status == .readyToPlay else { throw Failure.player }
        try record(["event": "open"])
        let when = CMTime(value: 38, timescale: 1)
        guard await player.seek(to: when, toleranceBefore: .zero, toleranceAfter: .zero) else {
            throw Failure.player
        }
        while !output.hasNewPixelBuffer(forItemTime: when) {
            try await Task.sleep(for: .milliseconds(10))
        }
        var display = CMTime.invalid
        guard let frame = output.copyPixelBuffer(forItemTime: when, itemTimeForDisplay: &display),
              abs(display.seconds - when.seconds) < 0.001 else { throw Failure.frame }
        try record(["event": "seek", "time": display.seconds, "lumaSHA256": try luma(frame)])
        player.play()
        let start = ProcessInfo.processInfo.systemUptime
        while player.currentTime().seconds < 40 {
            try await Task.sleep(for: .milliseconds(20))
        }
        player.pause()
        try record(["event": "play", "time": player.currentTime().seconds,
                    "elapsed": ProcessInfo.processInfo.systemUptime - start])
    }

    @MainActor
    static func main() async {
        do { try await check() }
        catch {
            FileHandle.standardError.write(Data("Media probe failed \(error)\n".utf8))
            exit(1)
        }
    }
}
