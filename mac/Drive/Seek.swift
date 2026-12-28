import AVFoundation
import CryptoKit
import Foundation

// A standalone native file reader. This process has neither an Astra client
// nor a gateway token. Invoke as "seek FILE SECONDS" with a mounted movie.
@main
struct Seek {
    enum Failure: Error { case arguments, movie, decode }

    // Read actual decoded samples. Exclude stride padding from the fingerprint
    // so the media lab can compare it with independently decoded luma bytes.
    static func fingerprint(_ pixels: CVPixelBuffer) throws -> (String, Int?) {
        let width = CVPixelBufferGetWidth(pixels)
        let height = CVPixelBufferGetHeight(pixels)
        guard CVPixelBufferGetPixelFormatType(pixels) == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
              CVPixelBufferGetPlaneCount(pixels) == 2,
              CVPixelBufferLockBaseAddress(pixels, .readOnly) == kCVReturnSuccess
        else { throw Failure.decode }
        defer { CVPixelBufferUnlockBaseAddress(pixels, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddressOfPlane(pixels, 0) else { throw Failure.decode }
        let stride = CVPixelBufferGetBytesPerRowOfPlane(pixels, 0)
        var hash = SHA256()
        for row in 0..<height {
            hash.update(bufferPointer: UnsafeRawBufferPointer(start: base + row * stride, count: width))
        }
        let digest = hash.finalize().map { String(format: "%02x", $0) }.joined()

        // The original Tide lab fixture contains a 16-bit frame identifier.
        // Return it if the expected row can be read. Other movies only need
        // the timestamp, dimensions and decoded pixel fingerprint.
        guard width == 1280, height == 720 else { return (digest, nil) }
        let luma = base.assumingMemoryBound(to: UInt8.self)
        var frame = 0
        for bit in 0..<16 {
            var sum = 0
            let center = 2 * (200 + bit * 16)
            for row in 672..<680 {
                for column in (center - 4)..<(center + 4) {
                    sum += Int(luma[row * stride + column])
                }
            }
            guard sum < 130 * 64 || sum > 180 * 64 else { return (digest, nil) }
            if sum > 180 * 64 { frame |= 1 << bit }
        }
        return (digest, frame)
    }

    static func read() async throws -> Data {
        let args = CommandLine.arguments
        guard args.count == 3, let seconds = Double(args[2]), seconds.isFinite, seconds >= 0
        else { throw Failure.arguments }
        let started = ProcessInfo.processInfo.systemUptime
        let url = URL(fileURLWithPath: args[1])
        let attrs = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard attrs.isRegularFile == true, let size = attrs.fileSize, size > 0 else {
            throw Failure.movie
        }
        let asset = AVURLAsset(url: url, options: [
            AVURLAssetReferenceRestrictionsKey: AVAssetReferenceRestrictions.forbidAll.rawValue
        ])
        let duration = try await asset.load(.duration).seconds
        guard duration.isFinite, seconds < duration,
              let track = try await asset.loadTracks(withMediaType: .video).first
        else { throw Failure.movie }

        let reader = try AVAssetReader(asset: asset)
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        ])
        output.alwaysCopiesSampleData = false
        guard reader.canAdd(output) else { throw Failure.decode }
        reader.add(output)
        let target = CMTime(seconds: seconds, preferredTimescale: 60_000)
        reader.timeRange = CMTimeRange(start: target, duration: CMTime(value: 1, timescale: 10))
        guard reader.startReading() else { throw Failure.decode }
        defer { reader.cancelReading() }
        guard let sample = output.copyNextSampleBuffer(), let pixels = sample.imageBuffer,
              sample.presentationTimeStamp.isNumeric else { throw Failure.decode }
        let actual = sample.presentationTimeStamp.seconds
        guard abs(actual - seconds) <= 0.1 else { throw Failure.decode }
        let (digest, marker) = try fingerprint(pixels)
        var report: [String: Any] = [
            "requestedSeconds": seconds, "actualSeconds": actual, "duration": duration,
            "width": CVPixelBufferGetWidth(pixels), "height": CVPixelBufferGetHeight(pixels),
            "size": size, "lumaSHA256": digest,
            "elapsed": ProcessInfo.processInfo.systemUptime - started
        ]
        if let marker { report["frame"] = marker }
        return try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys])
    }

    static func main() async {
        do {
            let report = try await read()
            print(String(decoding: report, as: UTF8.self))
        } catch Failure.arguments {
            FileHandle.standardError.write(Data("Usage: seek FILE SECONDS\n".utf8))
            exit(2)
        } catch {
            FileHandle.standardError.write(Data("AVFoundation could not decode the requested frame.\n".utf8))
            exit(1)
        }
    }
}
