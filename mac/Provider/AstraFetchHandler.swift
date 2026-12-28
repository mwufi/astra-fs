import Darwin
import FileProvider
import Foundation

/// Immutable item from one validated snapshot. Resolve once per invocation.
protocol AstraFetchItem: NSFileProviderItemProtocol, Sendable {
    var entry: RemoteFile { get }
    var commit: String { get }
    var itemVersion: NSFileProviderItemVersion { get }
}

protocol AstraRangeSource: Sendable {
    func read(_ entry: RemoteFile, commit: String, range: Range<Int64>) async throws -> Data
}

// WorkspaceAPI verifies 206, commit, Content-Range, exact length and SHA-256.
extension WorkspaceAPI: AstraRangeSource {}

/// Forward the replicated extension's two fetch methods here. The directory
/// must come from this domain's NSFileProviderManager.temporaryDirectoryURL().
final class AstraFetchHandler: NSObject, NSFileProviderPartialContentFetching, Sendable {
    typealias Resolver = @Sendable (NSFileProviderItemIdentifier) async throws -> any AstraFetchItem
    typealias VersionedResolver = @Sendable (
        NSFileProviderItemIdentifier, NSFileProviderItemVersion?
    ) async throws -> any AstraFetchItem
    private let resolve: VersionedResolver
    private let source: any AstraRangeSource
    private let temporaryDirectory: URL
    static let blockSize: Int64 = 2 << 20

    convenience init(source: any AstraRangeSource, temporaryDirectory: URL, resolve: @escaping Resolver) {
        self.init(source: source, temporaryDirectory: temporaryDirectory,
                  resolveVersion: { id, _ in try await resolve(id) })
    }

    init(source: any AstraRangeSource, temporaryDirectory: URL, resolveVersion: @escaping VersionedResolver) {
        self.source = source
        self.temporaryDirectory = temporaryDirectory
        self.resolve = resolveVersion
    }

    func fetchContents(for id: NSFileProviderItemIdentifier, version: NSFileProviderItemVersion?,
                       request: NSFileProviderRequest,
                       completionHandler: @escaping (URL?, NSFileProviderItem?, Error?) -> Void) -> Progress {
        fetch(id: id, version: version, extent: nil, alignment: 1) { url, item, _, _, error in
            completionHandler(url, item, error)
        }
    }

    typealias Reply = (URL?, NSFileProviderItem?, NSRange, NSFileProviderMaterializationFlags, Error?) -> Void

    func fetchPartialContents(for id: NSFileProviderItemIdentifier, version: NSFileProviderItemVersion,
                              request: NSFileProviderRequest, minimalRange: NSRange, aligningTo alignment: Int,
                              options: NSFileProviderFetchContentsOptions,
                              completionHandler: @escaping Reply) -> Progress {
        // Enforce strict content identity even on first materialization.
        fetch(id: id, version: version, extent: minimalRange, alignment: alignment, reply: completionHandler)
    }

    private func fetch(id: NSFileProviderItemIdentifier, version: NSFileProviderItemVersion?,
                       extent: NSRange?, alignment: Int, reply: @escaping Reply) -> Progress {
        let content = version?.contentVersion
        let metadata = version?.metadataVersion
        return Download(reply).start { [self] job in
            try Task.checkCancellation()
            // Copy Data across the task boundary, not the ObjC version object.
            let requested = content.map {
                NSFileProviderItemVersion(contentVersion: $0, metadataVersion: metadata ?? Data())
            }
            let item = try await resolve(id, requested)
            try Task.checkCancellation()
            let entry = item.entry
            let pin = item.commit
            guard item.itemIdentifier == id, entry.isFile, validPath(entry.path), validID(pin),
                  let size = entry.size, size >= 0 else { throw CocoaError(.fileReadCorruptFile) }
            let current = item.itemVersion
            guard content == nil || content == current.contentVersion,
                  extent != nil || metadata == nil || metadata == current.metadataVersion else {
                throw NSFileProviderError(.versionNoLongerAvailable)
            }
            let range = try Self.aligned(extent, to: alignment, size: size)
            job.progress.totalUnitCount = max(1, Int64(range.count))
            let fd = try job.create(in: temporaryDirectory)
            var closed = false
            defer { if !closed { Darwin.close(fd) } }
            var offset = range.lowerBound
            while offset < range.upperBound {
                try Task.checkCancellation()
                let next = offset + min(Self.blockSize, range.upperBound - offset)
                let data: Data
                do {
                    data = try await source.read(entry, commit: pin, range: offset..<next)
                } catch let error as NSFileProviderError where error.code == .noSuchItem {
                    // A missing pinned blob isn't evidence the live item was deleted.
                    throw NSFileProviderError(.versionNoLongerAvailable)
                }
                try Task.checkCancellation()
                guard data.count == next - offset else { throw CocoaError(.fileReadCorruptFile) }
                try Self.write(data, at: offset, to: fd)
                offset = next
                job.progress.completedUnitCount = offset - range.lowerBound
            }
            // On APFS, closing after pwrite can allocate a short unwritten
            // prefix. Explicitly release those blocks when supported. The
            // system ignores bytes before the returned range in either case.
            var info = stat()
            if range.lowerBound > 0, fstat(fd, &info) == 0, info.st_blksize > 0,
               range.lowerBound >= info.st_blksize {
                // F_PUNCHHOLE only accepts whole allocation blocks. File
                // Provider's requested alignment can be smaller, even 1.
                let prefix = range.lowerBound - range.lowerBound % Int64(info.st_blksize)
                var gap = fpunchhole_t(fp_flags: 0, reserved: 0, fp_offset: 0, fp_length: prefix)
                _ = Darwin.fcntl(fd, F_PUNCHHOLE, &gap)
            }
            closed = true
            guard Darwin.close(fd) == 0 else { throw diskError(errno) }
            try Task.checkCancellation()
            if range.isEmpty { job.progress.completedUnitCount = 1 }
            return (item, NSRange(location: Int(range.lowerBound), length: range.count))
        }
    }

    static func aligned(_ requested: NSRange?, to alignment: Int, size: Int64) throws -> Range<Int64> {
        guard size >= 0 else { throw CocoaError(.fileReadCorruptFile) }
        guard let requested else { return 0..<size }
        let start = Int64(requested.location), length = Int64(requested.length)
        guard alignment > 0, alignment.nonzeroBitCount == 1, requested.location != NSNotFound,
              start >= 0, start <= size, length >= 0, length <= size - start,
              length > 0 || size == 0 else { throw CocoaError(.fileReadUnknown) }
        // Subtract before adding so even requests near Int64.max can't wrap.
        let end = start + length, unit = Int64(alignment)
        let padding = (unit - end % unit) % unit
        return (start - start % unit)..<(end + min(padding, size - end))
    }

    private static func write(_ data: Data, at offset: Int64, to fd: Int32) throws {
        // A positional write preserves the real offset. Never fill the prefix.
        try data.withUnsafeBytes { buffer in
            guard let base = buffer.baseAddress else { throw CocoaError(.fileReadCorruptFile) }
            var done = 0
            while done < buffer.count {
                try Task.checkCancellation()
                let n = Darwin.pwrite(fd, base + done, buffer.count - done, offset + Int64(done))
                if n < 0, errno == EINTR { continue }
                guard n > 0 else { throw diskError(n < 0 ? errno : EIO) }
                done += n
            }
        }
    }
}

private func diskError(_ code: Int32) -> CocoaError {
    switch code {
    case ENOSPC, EDQUOT: return CocoaError(.fileWriteOutOfSpace)
    case EPERM, EACCES: return CocoaError(.fileWriteNoPermission)
    default: return CocoaError(.fileWriteUnknown)
    }
}

// File Provider accepts Cocoa and File Provider errors. Never return raw URLs,
// local temporary names, gateway response text, or URLSession user info.
private func publicError(_ error: Error) -> Error {
    if error is CancellationError { return CocoaError(.userCancelled) }
    if let error = error as? NSFileProviderError { return NSFileProviderError(error.code) }
    if let error = error as? CocoaError { return CocoaError(error.code) }
    if let error = error as? URLError {
        if error.code == .cancelled { return CocoaError(.userCancelled) }
        return NSFileProviderError(.serverUnreachable)
    }
    switch (error as? AstraError)?.status {
    case 401: return NSFileProviderError(.notAuthenticated)
    case 403: return CocoaError(.fileReadNoPermission)
    case 404: return NSFileProviderError(.versionNoLongerAvailable)
    case 429, 500, 502, 503, 504: return NSFileProviderError(.serverUnreachable)
    default: return CocoaError(.fileReadUnknown)
    }
}

/// The lock protects reply ownership, task and staging path. Cancellation
/// unlinks immediately even if the upstream resolver or reader is stalled.
/// Only the worker touches the fd. The OS releases an unlinked file on close.
private final class Download: @unchecked Sendable {
    typealias Success = (any AstraFetchItem, NSRange)
    let progress = Progress(totalUnitCount: -1)
    private let lock = NSLock()
    private var reply: AstraFetchHandler.Reply?
    private var task: Task<Void, Never>?
    private var staging: URL?

    init(_ reply: @escaping AstraFetchHandler.Reply) { self.reply = reply }

    func start(_ work: @escaping @Sendable (Download) async throws -> Success) -> Progress {
        progress.isCancellable = true
        progress.cancellationHandler = { [weak self] in self?.finish(.failure(CancellationError())) }
        lock.lock()
        task = Task.detached(priority: .userInitiated) { [self] in
            do { finish(.success(try await work(self))) }
            catch { finish(.failure(error)) }
        }
        lock.unlock()
        return progress
    }

    func create(in directory: URL) throws -> Int32 {
        lock.lock()
        defer { lock.unlock() }
        guard reply != nil else { throw CancellationError() }
        guard directory.isFileURL else { throw CocoaError(.fileWriteNoPermission) }
        let url = directory.appendingPathComponent("astra-fetch-" + UUID().uuidString)
        let fd = Darwin.open(url.path, O_CREAT | O_EXCL | O_NOFOLLOW | O_WRONLY | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw diskError(errno) }
        staging = url
        return fd
    }

    private func finish(_ result: Result<Success, Error>) {
        lock.lock()
        guard let reply else { lock.unlock(); return }
        self.reply = nil
        let worker = task
        task = nil
        let url = staging
        lock.unlock()

        progress.cancellationHandler = nil
        let failure: Error
        if progress.isCancelled {
            worker?.cancel()
            failure = CocoaError(.userCancelled)
        } else {
            switch result {
            case .success(let (item, range)):
                // The system owns the file from this point onwards.
                reply(url, item, range, [], nil)
                return
            case .failure(let error):
                failure = publicError(error)
            }
        }
        if let url { Darwin.unlink(url.path) }
        reply(nil, nil, NSRange(location: 0, length: 0), [], failure)
    }
}
