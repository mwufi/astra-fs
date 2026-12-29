import AVFoundation
import CryptoKit
import Foundation

@main
struct PlaybackProof {
    @MainActor
    static func main() async {
        let args = CommandLine.arguments
        guard args.count >= 4, isatty(STDIN_FILENO) == 0, let url = URL(string: args[1]),
              let size = Int64(args[2]), size > 0,
              let filename = URLComponents(url: url, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "path" })?.value,
              let token = readLine(), !token.isEmpty
        else {
            fail("Run playback-proof URL SIZE SECONDS [SECONDS ...] with the bearer token on stdin")
        }

        let video = AstraVideo(url: url, token: token, size: size, filename: filename)
        let generator = AVAssetImageGenerator(asset: video.asset)
        generator.appliesPreferredTrackTransform = true
        generator.maximumSize = CGSize(width: 640, height: 640)
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero

        var frames: [[String: Any]] = []
        do {
            for arg in args.dropFirst(3) {
                guard let seconds = Double(arg), seconds.isFinite, seconds >= 0 else {
                    fail("Expected a nonnegative time in seconds")
                }
                let time = CMTime(seconds: seconds, preferredTimescale: 60_000)
                let (image, actual) = try await generator.image(at: time)
                let (digest, color) = try fingerprint(image)
                frames.append([
                    "requestedSeconds": seconds, "actualSeconds": actual.seconds,
                    "width": image.width, "height": image.height,
                    "thumbnailSHA256": digest, "centerRGB": color, "bytesReceived": video.bytesReceived
                ])
            }
            video.cancel()
            let traffic = video.traffic
            let result: [String: Any] = [
                "size": size, "frames": frames, "rangeRequests": traffic.requests,
                "bytesRequested": traffic.requested, "bytesReceived": traffic.received,
                "verifiedBytes": traffic.verified, "uniqueBytes": traffic.unique,
                "repeatedBytes": traffic.repeated, "unverifiedBytes": traffic.unverified
            ]
            let json = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
            print(String(decoding: json, as: UTF8.self))
        } catch {
            video.cancel()
            let err = error as NSError
            let traffic = video.traffic
            fail("Playback proof failed (\(err.domain) \(err.code)), received \(traffic.received) bytes, \(traffic.unverified) unverified")
        }
    }

    private static func fingerprint(_ image: CGImage) throws -> (String, [Int]) {
        let w = image.width, h = image.height
        let format = CGBitmapInfo.byteOrder32Big.rawValue | CGImageAlphaInfo.premultipliedLast.rawValue
        var rgba = Data(count: w * h * 4)
        try rgba.withUnsafeMutableBytes { bytes in
            let space = image.colorSpace?.model == .rgb ? image.colorSpace : nil
            guard let context = CGContext(data: bytes.baseAddress, width: w, height: h,
                    bitsPerComponent: 8, bytesPerRow: w * 4,
                    space: space ?? CGColorSpaceCreateDeviceRGB(), bitmapInfo: format)
            else { throw CocoaError(.coderInvalidValue) }
            context.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        }
        let side = min(8, w, h)
        var sums = [0, 0, 0]
        for row in 0..<side {
            for column in 0..<side {
                let pixel = ((h - side) / 2 + row) * w + (w - side) / 2 + column
                for i in sums.indices { sums[i] += Int(rgba[pixel * 4 + i]) }
            }
        }
        let color = sums.map { ($0 + side * side / 2) / (side * side) }
        let digest = SHA256.hash(data: rgba).map { String(format: "%02x", $0) }.joined()
        return (digest, color)
    }

    private static func fail(_ message: String) -> Never {
        FileHandle.standardError.write(Data("\(message)\n".utf8))
        exit(1)
    }
}
