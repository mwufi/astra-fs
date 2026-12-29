import AVFoundation
import CryptoKit
import Foundation
import UniformTypeIdentifiers

/// Retain this object for the lifetime of the player item or image generator.
/// Launch with --astra-adaptive-scrub to try shorter read-ahead after paused seeks.
@MainActor
public final class AstraVideo {
    public let asset: AVURLAsset
    private let loader: VideoRangeLoader

    public init(url: URL, token: String, size: Int64, filename: String) {
        let ext = (("video-" + (filename as NSString).lastPathComponent) as NSString).pathExtension.lowercased()
        let type = UTType(filenameExtension: ext, conformingTo: .movie)
        let source = URL(string: "astra-video://asset/\(UUID().uuidString)")!
            .appendingPathExtension(type?.preferredFilenameExtension ?? "mp4")
        asset = AVURLAsset(url: source, options: [
            AVURLAssetReferenceRestrictionsKey: AVAssetReferenceRestrictions.forbidAll.rawValue
        ])
        loader = VideoRangeLoader(source: source, url: url, token: token, size: size, type: type)
        asset.resourceLoader.setDelegate(loader, queue: loader.queue)
    }

    /// Body bytes delivered by URLSession, including partial reads. Cache hits add zero.
    public var bytesReceived: Int64 { traffic.received }
    public var traffic: VideoTraffic { loadState.traffic }
    var loadState: (traffic: VideoTraffic, failed: Bool) {
        loader.queue.sync { (loader.traffic, loader.failed) }
    }

    /// Report AVPlayer progress about four times a second to bound audio
    /// read-ahead. Image generators and other consumers need no updates.
    public func observe(duration: Double, position: Double, playing: Bool) {
        loader.queue.async { [loader] in
            loader.update(duration: duration, position: position, playing: playing)
        }
    }

    public func beginSeek() {
        loader.queue.async { [loader] in loader.beginSeek() }
    }

    public func cancel() {
        // Let AVFoundation propagate the delegate's cancellation error. Calling
        // asset.cancelLoading() here can strand an outstanding image(at:) await.
        loader.queue.sync { loader.stop() }
    }

    deinit {
        loader.queue.async { [loader] in loader.stop() }
    }
}

// Both frameworks' delegate callbacks and all mutable state share this serial queue.
private final class VideoRangeLoader: NSObject, AVAssetResourceLoaderDelegate,
    URLSessionDataDelegate, @unchecked Sendable
{
    let queue = DispatchQueue(label: "astra.video.ranges", qos: .userInitiated)
    private(set) var traffic = VideoTraffic()
    private(set) var failed = false
    private let source: URL
    private let size: Int64
    private let commit: String?
    private let type: String?
    private var base: URLRequest?
    private var session: URLSession?
    private var etag: String?

    private struct Read {
        let request: AVAssetResourceLoadingRequest
        let data: AVAssetResourceLoadingDataRequest
        let end: Int64
        let smallSequence: Bool
        var live: Bool { !request.isCancelled && !request.isFinished }
    }

    private final class Transfer {
        let read: Read
        let task: URLSessionDataTask
        let range: Range<Int64>
        let window: Range<Int64>
        var tag: String?
        var digest: String?
        var body = Data()

        var validBody: Bool {
            guard body.count == range.count, let digest else { return false }
            return SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined() == digest
        }

        init(read: Read, task: URLSessionDataTask, range: Range<Int64>, window: Range<Int64>) {
            self.read = read
            self.task = task
            self.range = range
            self.window = window
        }
    }

    private var waiting: [Read] = []
    private var inFlight = [Transfer]()
    private var cache: VideoPages
    private var ahead = VideoReadAhead(
        adaptiveScrub: ProcessInfo.processInfo.arguments.contains("--astra-adaptive-scrub")
    )
    private var wake: DispatchTime?

    init(source: URL, url: URL, token: String, size: Int64, type: UTType?) {
        self.source = source
        self.size = size
        self.cache = VideoPages(size: size)
        self.commit = Self.pinnedCommit(url)
        self.type = type?.identifier
        super.init()
        guard commit != nil, size > 0, let type, !type.isDynamic,
              !token.isEmpty, token.utf8.allSatisfy({ (33...126).contains($0) })
        else { return }

        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        base = request

        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 60
        let callbacks = OperationQueue()
        callbacks.maxConcurrentOperationCount = 1
        callbacks.underlyingQueue = queue
        session = URLSession(configuration: config, delegate: self, delegateQueue: callbacks)
    }

    private static func pinnedCommit(_ url: URL) -> String? {
        guard url.baseURL == nil, let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let host = parts.percentEncodedHost?.lowercased(), !host.isEmpty,
              parts.user == nil, parts.password == nil, parts.fragment == nil,
              parts.percentEncodedPath == "/v1/file",
              let items = parts.queryItems, items.count == 2,
              let ref = items.first(where: { $0.name == "ref" })?.value,
              ref.utf8.count == 64, ref.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              let path = items.first(where: { $0.name == "path" })?.value,
              !path.contains("\0"),
              path.split(separator: "/", omittingEmptySubsequences: false)
                .allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." })
        else { return nil }
        let scheme = parts.scheme?.lowercased()
        let local = ["127.0.0.1", "[::1]", "localhost"].contains(host)
        return scheme == "https" || (scheme == "http" && local) ? ref : nil
    }

    func update(duration: Double, position: Double, playing: Bool) {
        ahead.update(duration: duration, position: position, playing: playing, size: size,
                     now: ProcessInfo.processInfo.systemUptime)
        pump()
    }

    func beginSeek() {
        ahead.seek()
    }

    func stop(_ error: URLError = URLError(.cancelled)) {
        guard let session else { return }
        self.session = nil
        base = nil
        wake = nil
        cache.removeAll()
        session.invalidateAndCancel()
        if let first = inFlight.first { waiting.append(first.read) }
        inFlight.removeAll()
        for read in waiting where read.live {
            read.request.finishLoading(with: error)
        }
        waiting.removeAll()
    }

    func resourceLoader(_ resourceLoader: AVAssetResourceLoader,
                        shouldWaitForLoadingOfRequestedResource request: AVAssetResourceLoadingRequest) -> Bool {
        guard request.request.url == source, session != nil, let type,
              !request.isCancelled, !request.isFinished, waiting.count < 16
        else { return false }

        if let info = request.contentInformationRequest {
            if let allowed = info.allowedContentTypes, !allowed.isEmpty, !allowed.contains(type) {
                return false
            }
            info.contentType = type
            info.contentLength = size
            info.isByteRangeAccessSupported = true
            // This is a complete pinned object. Ask for sample reads instead of
            // the progressive read-to-EOF AVPlayer can issue even while paused.
            info.isEntireLengthAvailableOnDemand = true
        }
        guard let data = request.dataRequest else {
            guard request.contentInformationRequest != nil else { return false }
            request.finishLoading()
            return true
        }
        let start = data.requestedOffset
        guard start >= 0, start <= size, data.requestedLength >= 0 else { return false }
        let end = data.requestsAllDataToEndOfResource
            ? size : start + min(size - start, Int64(data.requestedLength))
        guard (start...end).contains(data.currentOffset) else { return false }
        let small = ahead.observe(start..<end)
        waiting.append(Read(request: request, data: data, end: end, smallSequence: small))
        pump()
        return true
    }

    func resourceLoader(_ resourceLoader: AVAssetResourceLoader,
                        didCancel request: AVAssetResourceLoadingRequest) {
        waiting.removeAll { $0.request === request }
        for transfer in inFlight where transfer.read.request === request {
            transfer.task.cancel()
        }
        pump()
    }

    private func resume(at deadline: DispatchTime) {
        if let wake, wake <= deadline { return }
        wake = deadline
        queue.asyncAfter(deadline: deadline) { [weak self] in
            guard let self, self.wake == deadline else { return }
            self.wake = nil
            self.pump()
        }
    }

    // One sample at a time, even while cancelling. For a sustained run of tiny
    // interleaved samples we can overlap two verified GETs on the pinned ETag.
    private func pump() {
        guard inFlight.isEmpty, let session, var request = base else { return }
        var deferred = 0
        while waiting.count > deferred {
            let read = waiting.removeFirst()
            guard read.live else { continue }
            let offset = read.data.currentOffset
            if offset == read.end {
                read.request.finishLoading()
                continue
            }
            let remaining = offset..<read.end
            if let data = cache.cached(remaining) {
                read.data.respond(with: data)
                waiting.append(read)
                deferred = 0
                continue
            }
            if read.smallSequence, ahead.shouldDefer(offset: offset, size: size, pageSize: cache.pageSize,
                                                    now: ProcessInfo.processInfo.systemUptime) {
                // Wait off the transfer slot. A seek or a larger sample can
                // still arrive, read from cache, or start a new HTTP request.
                waiting.append(read)
                deferred += 1
                resume(at: .now() + .milliseconds(200))
                continue
            }
            let window = cache.missing(remaining, ahead: &ahead, allowPair: read.smallSequence && etag != nil)
            var start = window.lowerBound
            while start < window.upperBound {
                let range = start..<(start + min(8 * cache.pageSize, window.upperBound - start))
                request.setValue("bytes=\(range.lowerBound)-\(range.upperBound - 1)", forHTTPHeaderField: "Range")
                request.setValue(etag, forHTTPHeaderField: "If-Match")
                let task = session.dataTask(with: request)
                inFlight.append(Transfer(read: read, task: task, range: range, window: window))
                traffic.request(range)
                task.resume()
                start = range.upperBound
            }
            return
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping @Sendable (URLSession.ResponseDisposition) -> Void) {
        guard let active = inFlight.first(where: { $0.task === dataTask }), active.read.live, active.tag == nil,
              let http = response as? HTTPURLResponse, http.url == base?.url, http.statusCode == 206,
              http.value(forHTTPHeaderField: "Content-Range") ==
                "bytes \(active.range.lowerBound)-\(active.range.upperBound - 1)/\(size)",
              http.value(forHTTPHeaderField: "Content-Length") == String(active.range.count),
              http.value(forHTTPHeaderField: "Transfer-Encoding") == nil,
              (http.value(forHTTPHeaderField: "Content-Encoding") ?? "identity").lowercased() == "identity",
              http.mimeType?.hasPrefix("multipart/") != true,
              let commit, http.value(forHTTPHeaderField: "X-Astra-Commit") == commit,
              let digest = http.value(forHTTPHeaderField: "X-Astra-SHA256"),
              digest.utf8.count == 64, digest.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              let tag = http.value(forHTTPHeaderField: "ETag"),
              tag.hasPrefix("\""), tag.hasSuffix("\""), tag.utf8.count > 2,
              tag.utf8.dropFirst().dropLast().allSatisfy({ $0 == 33 || (35...126).contains($0) }),
              etag == nil || etag == tag
        else {
            completionHandler(.cancel)
            return
        }
        active.tag = tag
        active.digest = digest
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard session === self.session else { return }
        traffic.receive(data.count)
        guard let active = inFlight.first(where: { $0.task === dataTask }), active.read.live, active.tag != nil,
              data.count <= active.range.count - active.body.count
        else {
            dataTask.cancel()
            return
        }
        active.body.append(data)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let index = inFlight.firstIndex(where: { $0.task === task }) else { return }
        let active = inFlight.remove(at: index)
        let read = active.read
        guard read.live else {
            pump()
            return
        }
        guard error == nil, let tag = active.tag, active.validBody,
              active.window.contains(read.data.currentOffset)
        else {
            failed = true
            // stop finishes the shared request once, even if its peer is still running.
            if inFlight.isEmpty { waiting.append(read) }
            stop(URLError(.badServerResponse))
            return
        }
        etag = tag
        traffic.verify(active.range)
        cache.insert(active.range, body: active.body)
        // The two GETs may finish out of order. Advance the sequential cursor once.
        guard inFlight.isEmpty else { return }
        ahead.completed(active.window)
        waiting.insert(read, at: 0)
        pump()
    }
}
