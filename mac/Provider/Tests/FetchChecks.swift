import Darwin
import FileProvider
import Foundation

private let gib: Int64 = 1 << 30
private let big: Int64 = 5 * gib + 5_907
private let block = AstraFetchHandler.blockSize
private let pin = String(repeating: "b", count: 64)
private let path = "scenes/渚 + #.blend"
private let key = NSFileProviderItemIdentifier("opaque-id")
private let empty = NSRange(location: 0, length: 0)

private func require(_ value: Bool, _ reason: String = #function, line: Int = #line) throws {
    if !value { throw AstraError("Failure on line \(line) in \(reason)") }
}

private func fixtureVersion(_ content: UInt8 = 7, _ metadata: UInt8 = 2) -> NSFileProviderItemVersion {
    NSFileProviderItemVersion(contentVersion: Data([content]), metadataVersion: Data([metadata]))
}

private final class Fixture: NSObject, AstraFetchItem, @unchecked Sendable {
    let entry: RemoteFile
    let commit: String
    let itemVersion: NSFileProviderItemVersion
    let itemIdentifier: NSFileProviderItemIdentifier
    let parentItemIdentifier = NSFileProviderItemIdentifier.rootContainer
    var filename: String { entry.name }
    var documentSize: NSNumber? { entry.size.map(NSNumber.init(value:)) }

    init(size: Int64? = big, name: String = path, kind: String = "file", commit: String = pin,
         id: NSFileProviderItemIdentifier = key, current: NSFileProviderItemVersion = fixtureVersion()) {
        entry = RemoteFile(path: name, kind: kind, mtime: 1, mode: 0o644, size: size)
        self.commit = commit
        itemIdentifier = id
        itemVersion = current
    }
}

private func bytes(from offset: Int64, count: Int) -> Data {
    var data = Data(count: count)
    data.withUnsafeMutableBytes { (buffer: UnsafeMutableRawBufferPointer) in
        for n in 0..<count {
            let pos = Int(offset) + n
            let high = (pos >> 16) ^ (pos >> 24) ^ (pos >> 32)
            buffer[n] = UInt8(truncatingIfNeeded: pos ^ (pos >> 8) ^ high)
        }
    }
    return data
}

private actor Reader: AstraRangeSource {
    enum Fault { case none, short, extra, gone, offline, stalled, cancelled }
    let fault: Fault
    var ranges: [Range<Int64>] = []
    var pending: CheckedContinuation<Void, Never>?
    var finished = false
    init(_ fault: Fault = .none) { self.fault = fault }

    func read(_ entry: RemoteFile, commit: String, range: Range<Int64>) async throws -> Data {
        try require(commit == pin && entry.path == path && !range.isEmpty && range.count <= block)
        ranges.append(range)
        var count = range.count
        if ranges.count == 2 {
            switch fault {
            case .short: count -= 1
            case .extra: count += 1
            case .offline: throw URLError(.networkConnectionLost, userInfo: [NSURLErrorFailingURLStringErrorKey: "secret"])
            case .gone: throw NSFileProviderError(.noSuchItem)
            case .cancelled: throw CancellationError()
            case .stalled:
                await withCheckedContinuation { pending = $0 }
                finished = true
            case .none: break
            }
        }
        return bytes(from: range.lowerBound, count: count)
    }

    func isWaiting() -> Bool { pending != nil }
    func release() {
        pending?.resume()
        pending = nil
    }
}

private actor Resolver {
    var calls = 0
    let first: Fixture
    init(_ first: Fixture) { self.first = first }
    func item() -> Fixture {
        calls += 1
        return calls == 1 ? first : Fixture(commit: String(repeating: "e", count: 64), current: fixtureVersion(99))
    }
}

private struct ResultRecord: @unchecked Sendable {
    let url: URL?
    let item: NSFileProviderItem?
    let range: NSRange
    let flags: NSFileProviderMaterializationFlags
    let error: Error?
}

private final class Receipt: @unchecked Sendable {
    private let lock = NSLock()
    private var replies: [ResultRecord] = []
    var count: Int { lock.withLock { replies.count } }
    func deliver(_ url: URL?, _ item: NSFileProviderItem?, _ range: NSRange,
                 _ flags: NSFileProviderMaterializationFlags, _ error: Error?) {
        lock.withLock {
            replies.append(ResultRecord(url: url, item: item, range: range, flags: flags, error: error))
        }
    }
    func first() async throws -> ResultRecord {
        try await until { self.count > 0 }
        try require(count == 1)
        return lock.withLock { replies[0] }
    }
}

private func until(_ ready: () async -> Bool) async throws {
    let stop = ContinuousClock.now + .seconds(5)
    while !(await ready()) {
        try require(ContinuousClock.now < stop, "timeout")
        try await Task.sleep(for: .milliseconds(2))
    }
}

private func fetch(_ handler: AstraFetchHandler, _ request: NSRange? = nil, alignment: Int = 4096,
                   requested: NSFileProviderItemVersion? = nil, strict: Bool = true,
                   id: NSFileProviderItemIdentifier = key) -> (Progress, Receipt) {
    let receipt = Receipt()
    if let request {
        let progress = handler.fetchPartialContents(for: id, version: requested ?? fixtureVersion(),
            request: NSFileProviderRequest(), minimalRange: request, aligningTo: alignment,
            options: strict ? [.strictVersioning] : [], completionHandler: receipt.deliver)
        return (progress, receipt)
    }
    let progress = handler.fetchContents(for: id, version: requested,
                                        request: NSFileProviderRequest()) { url, item, error in
        receipt.deliver(url, item, empty, [], error)
    }
    return (progress, receipt)
}

private func verify(_ result: ResultRecord, item: any AstraFetchItem, extent: Range<Int64>, partial: Bool = true) throws {
    guard let url = result.url, result.error == nil else { throw result.error ?? AstraError("Missing file") }
    defer { try? FileManager.default.removeItem(at: url) } // Simulate the system taking ownership.
    try require(result.item === item && result.flags.isEmpty)
    try require(result.range == (partial ? NSRange(location: Int(extent.lowerBound), length: extent.count) : empty))
    var info = stat()
    try require(lstat(url.path, &info) == 0 && info.st_mode & S_IFMT == S_IFREG)
    try require(info.st_size == extent.upperBound && info.st_mode & 0o777 == 0o600)
    let allocated = info.st_blocks * 512
    try require(allocated <= Int64(extent.count) + 16_384, "allocated \(allocated), fetched \(extent.count)")
    if extent.lowerBound > 2 * gib {
        print("offset \(extent.lowerBound), fetched \(extent.count), allocated \(allocated)")
    }
    let file = try FileHandle(forReadingFrom: url)
    defer { try? file.close() }
    if extent.lowerBound > 0 {
        try file.seek(toOffset: UInt64(extent.lowerBound - 1))
        try require(try file.read(upToCount: 1) == Data([0]))
    }
    try file.seek(toOffset: UInt64(extent.lowerBound))
    var start = extent.lowerBound
    while start < extent.upperBound {
        let n = Int(min(128 << 10, extent.upperBound - start))
        try require(try file.read(upToCount: n) == bytes(from: start, count: n))
        start += Int64(n)
    }
    try require(try file.read(upToCount: 1) == nil)
}

private func failure(_ receipt: Receipt, in directory: URL, expected: Error? = nil) async throws {
    let result = try await receipt.first()
    try require(result.url == nil && result.item == nil && result.range == empty && result.flags.isEmpty)
    guard let error = result.error as NSError? else { throw AstraError("No error returned") }
    if let expected = expected as NSError? {
        try require(error.domain == expected.domain && error.code == expected.code, "unexpected error \(error.code)")
    }
    try require(!String(describing: error.userInfo).contains("secret"))
    try require(try FileManager.default.contentsOfDirectory(atPath: directory.path).isEmpty)
}

private func handler(_ directory: URL, _ source: any AstraRangeSource, _ item: Fixture) -> AstraFetchHandler {
    AstraFetchHandler(source: source, temporaryDirectory: directory) { _ in item }
}

@main private struct FetchChecks {
    static func main() async {
        do { try await run() }
        catch {
            print("FAILED \(error)")
            exit(1)
        }
    }
    static func run() async throws {
        let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        try await sparse(directory)
        try await full(directory)
        try await invalid(directory)
        try await faults(directory)
        try await cancellation(directory)
        try await concurrency(directory)
        try await recovery(directory)
        try await history(directory)
        if CommandLine.arguments.count == 3 { try await network(directory, CommandLine.arguments[2]) }
        try require(try FileManager.default.contentsOfDirectory(atPath: directory.path).isEmpty)
        print("PASS all fetch checks")
    }

    static func history(_ dir: URL) async throws {
        let source = Reader()
        let folder = RemoteFile(path: "scenes", kind: "dir", mtime: 1, mode: 0o755, size: nil)
        let entries = [folder, Fixture().entry]
        let tree = FileTree(commit: pin, entries: entries)
        let index = try AstraProviderIndex(scope: "fixture", ref: "main", tree: tree, historyLimit: 2)
        let old = try index.item(path: path)
        let api = AstraFetchHandler(source: source, temporaryDirectory: dir, index: index)
        let second = String(repeating: "d", count: 64)
        try index.apply(FileTree(commit: second, entries: entries), from: pin)
        let request = NSRange(location: Int(4 * gib + 49), length: 1)
        let (_, retained) = fetch(api, request, requested: old.itemVersion, id: old.itemIdentifier)
        try verify(try await retained.first(), item: old, extent: (4 * gib)..<(4 * gib + 4_096))
        try index.apply(FileTree(commit: String(repeating: "e", count: 64), entries: entries), from: second)
        let (_, expired) = fetch(api, request, requested: old.itemVersion, id: old.itemIdentifier)
        try await failure(expired, in: dir, expected: NSFileProviderError(.versionNoLongerAvailable))
        try require(await source.ranges.count == 1)
        print("PASS retained snapshot and stale rejection after index eviction")
    }

    static func sparse(_ dir: URL) async throws {
        let item = Fixture()
        let source = Reader()
        let api = handler(dir, source, item)
        let offset = 3 * gib + 1_048_576
        let (progress, receipt) = fetch(api, NSRange(location: Int(offset + 16_380), length: 9),
                                        alignment: 16_384, requested: fixtureVersion(7, 8))
        try verify(try await receipt.first(), item: item, extent: offset..<(offset + 32_768))
        try require(progress.completedUnitCount == 32_768 && progress.totalUnitCount == 32_768)
        let (_, tail) = fetch(api, NSRange(location: Int(big - 8), length: 8), alignment: 16_384)
        try verify(try await tail.first(), item: item, extent: (5 * gib)..<big)
        let ranges = await source.ranges
        try require(ranges == [offset..<(offset + 32_768), (5 * gib)..<big])
        let short = 8 << 20
        let (_, middle) = fetch(api, NSRange(location: short + 7, length: 9))
        try verify(try await middle.first(), item: item, extent: Int64(short)..<Int64(short + 4_096))
        let (_, tiny) = fetch(api, NSRange(location: short + 7, length: 9), alignment: 1)
        try verify(try await tiny.first(), item: item, extent: Int64(short + 7)..<Int64(short + 16))
        let retained = AstraFetchHandler(source: source, temporaryDirectory: dir) { id, requested in
            try require(id == key && requested?.contentVersion == Data([7]) && requested?.metadataVersion == Data([2]))
            return item
        }
        let (_, retainedReply) = fetch(retained, NSRange(location: 9, length: 7))
        try verify(try await retainedReply.first(), item: item, extent: 0..<4_096)
        let edge = NSRange(location: Int.max - 11, length: 11)
        try require(try AstraFetchHandler.aligned(edge, to: 4_096, size: .max) == (Int64.max - 4_095)..<Int64.max)
    }

    static func full(_ dir: URL) async throws {
        for size in [0, 17, 21 * block + 191] {
            let item = Fixture(size: size)
            let resolver = Resolver(item)
            let source = Reader()
            let api = AstraFetchHandler(source: source, temporaryDirectory: dir) { _ in await resolver.item() }
            let (progress, receipt) = fetch(api)
            try verify(try await receipt.first(), item: item, extent: 0..<size, partial: false)
            try require(progress.fractionCompleted == 1)
            try require(await resolver.calls == 1)
            let requests = await source.ranges
            try require(requests.count == (size + block - 1) / block)
            try require(requests.map(\.count).reduce(0, +) == size)
            print("full \(size), reads \(requests.count), peak block \(requests.map(\.count).max() ?? 0)")
        }
        let item = Fixture(size: 0)
        let (_, receipt) = fetch(handler(dir, Reader(), item), empty)
        try verify(try await receipt.first(), item: item, extent: 0..<0)
    }

    static func invalid(_ dir: URL) async throws {
        let source = Reader()
        let api = handler(dir, source, Fixture())
        let stale = NSFileProviderError(.versionNoLongerAvailable)
        for strict in [false, true] {
            let (_, receipt) = fetch(api, NSRange(location: 0, length: 1), requested: fixtureVersion(12), strict: strict)
            try await failure(receipt, in: dir, expected: stale)
        }
        for old in [fixtureVersion(9), fixtureVersion(7, 9)] {
            try await failure(fetch(api, requested: old).1, in: dir, expected: stale)
        }
        let bad = [(0, 1, 0), (0, 1, 3), (0, 1, -2), (-1, 2, 2), (3, -1, 1), (2, 0, 2),
                   (2, Int.max, 4), (NSNotFound, 1, 1), (Int(big), 1, 1), (Int(big) - 5, 6, 4_096)]
        for (start, length, unit) in bad {
            try await failure(fetch(api, NSRange(location: start, length: length), alignment: unit).1, in: dir)
        }
        for item in [Fixture(size: nil), Fixture(size: -1), Fixture(kind: "dir"), Fixture(name: "../escape"),
                     Fixture(id: .rootContainer), Fixture(commit: "main")] {
            try await failure(fetch(handler(dir, source, item)).1, in: dir)
        }
        let missing = AstraFetchHandler(source: source, temporaryDirectory: dir) { _ in
            throw NSFileProviderError(.noSuchItem)
        }
        try await failure(fetch(missing).1, in: dir, expected: NSFileProviderError(.noSuchItem))
        try await failure(fetch(handler(dir.appendingPathComponent("does-not-exist"), source, Fixture())).1, in: dir)
        try require(await source.ranges.isEmpty)
        print("PASS stale, malformed, invalid item, missing destination and overflow checks")
    }

    static func faults(_ dir: URL) async throws {
        let cases: [(Reader.Fault, Error)] = [
            (.short, CocoaError(.fileReadCorruptFile)), (.extra, CocoaError(.fileReadCorruptFile)),
            (.gone, NSFileProviderError(.versionNoLongerAvailable)), (.offline, NSFileProviderError(.serverUnreachable)),
            (.cancelled, CocoaError(.userCancelled))
        ]
        for (fault, expected) in cases {
            let source = Reader(fault)
            let api = handler(dir, source, Fixture())
            let (_, receipt) = fetch(api, NSRange(location: Int(3 * gib + 9), length: Int(block + 31)))
            try await failure(receipt, in: dir, expected: expected)
            try require(await source.ranges.count == 2)
        }
        print("PASS cleanup and sanitized errors after partial output")
    }

    static func cancellation(_ dir: URL) async throws {
        for partial in [false, true] {
            let source = Reader(.stalled)
            let api = handler(dir, source, Fixture())
            let extent = NSRange(location: Int(3 * gib + 9), length: Int(block + 31))
            let (progress, receipt) = fetch(api, partial ? extent : nil)
            try await until { await source.isWaiting() }
            try require(progress.completedUnitCount == block && progress.isCancellable)
            try require(try FileManager.default.contentsOfDirectory(atPath: dir.path).count == 1)
            let clock = ContinuousClock.now
            progress.cancel()
            progress.cancel()
            try await failure(receipt, in: dir, expected: CocoaError(.userCancelled))
            try require(ContinuousClock.now - clock < .seconds(1))
            await source.release()
            try await until { await source.finished }
            try await Task.sleep(for: .milliseconds(10))
            try require(receipt.count == 1)
            try require(await source.ranges.count == 2)
        }
        print("PASS cancellation unlinks before stalled reader is released and replies once")
    }

    static func concurrency(_ dir: URL) async throws {
        let item = Fixture(size: 65_536)
        let source = Reader()
        let api = handler(dir, source, item)
        let requests = (0..<16).map { fetch(api, NSRange(location: $0 * 4_096 + 7, length: 1)) }
        var seen = Set<URL>()
        for (i, pair) in requests.enumerated() {
            let record = try await pair.1.first()
            guard let url = record.url else { throw AstraError("Concurrent missing result") }
            try require(seen.insert(url).inserted)
            pair.0.cancel() // Cancellation after handoff cannot unlink a successful download.
            let start = Int64(i * 4_096)
            try verify(record, item: item, extent: start..<(start + 4_096))
        }
        try require(await source.ranges.count == 16)
        try require(requests.allSatisfy { $0.1.count == 1 })
        print("PASS 16 concurrent partial reads")
    }

    static func recovery(_ dir: URL) async throws {
        let files = FileManager.default
        let (_, receipt) = fetch(handler(dir, Reader(), Fixture(size: 87)))
        let handedOff = try await receipt.first()
        try require(handedOff.url != nil && handedOff.error == nil)
        let keep = dir.appendingPathComponent("astra-fetch-different-name")
        let other = dir.appendingPathComponent("astra-fetch-" + UUID().uuidString)
        let alias = dir.appendingPathComponent("astra-fetch-" + UUID().uuidString)
        let directory = dir.appendingPathComponent("astra-fetch-" + UUID().uuidString)
        let link = dir.appendingPathComponent("astra-fetch-" + UUID().uuidString)
        try Data([42]).write(to: keep)
        try Data([27]).write(to: other)
        try files.setAttributes([.posixPermissions: 0o600], ofItemAtPath: other.path)
        try files.linkItem(at: other, to: link)
        try files.createDirectory(at: directory, withIntermediateDirectories: false)
        try files.createSymbolicLink(at: alias, withDestinationURL: keep)
        try require(try AstraFetchHandler.reclaimAfterRestart(in: dir) == 1)
        try require(try AstraFetchHandler.reclaimAfterRestart(in: dir) == 0)
        try require(try Data(contentsOf: alias) == Data([42]))
        try require(try Data(contentsOf: link) == Data([27]))
        for survivor in [alias, link, directory, other, keep] { try files.removeItem(at: survivor) }
        try require(try files.contentsOfDirectory(atPath: dir.path).isEmpty)
        print("PASS quiescent restart cleanup preserved unrelated files, links and directories")
    }

    static func network(_ dir: URL, _ port: String) async throws {
        guard let port = UInt16(port), port > 0 else { throw AstraError("Invalid loopback port") }
        let origin = try SessionOrigin(address: "http://127.0.0.1:\(port)", token: "astra_v1_" + pin)
        let api = WorkspaceAPI(origin: origin)
        let item = Fixture()
        let extent = NSRange(location: Int(4 * gib + 17), length: 777)
        let (_, receipt) = fetch(handler(dir, api, item), extent, alignment: 16_384)
        try verify(try await receipt.first(), item: item, extent: (4 * gib)..<(4 * gib + 16_384))
        for name in ["pin", "digest", "range", "status", "length", "redirect"] {
            let (_, receipt) = fetch(handler(dir, api, Fixture(name: name)), extent, alignment: 16_384)
            try await failure(receipt, in: dir)
        }
        let failures: [(String, Error)] = [
            ("expired", NSFileProviderError(.notAuthenticated)),
            ("denied", CocoaError(.fileReadNoPermission)),
            ("absent", NSFileProviderError(.versionNoLongerAvailable)),
            ("busy", NSFileProviderError(.serverUnreachable))
        ]
        for (name, error) in failures {
            let (_, failed) = fetch(handler(dir, api, Fixture(name: name)), extent, alignment: 16_384)
            try await failure(failed, in: dir, expected: error)
        }
        let full = Fixture(size: block + 75, name: "full")
        let (_, fullReceipt) = fetch(handler(dir, api, full), requested: fixtureVersion())
        try verify(try await fullReceipt.first(), item: full, extent: 0..<(block + 75), partial: false)
        let (progress, stalled) = fetch(handler(dir, api, Fixture(name: "hang")), extent, alignment: 16_384)
        let started = dir.deletingLastPathComponent().appendingPathComponent("started")
        try await until { FileManager.default.fileExists(atPath: started.path) }
        progress.cancel()
        try await failure(stalled, in: dir, expected: CocoaError(.userCancelled))
        let stopped = started.deletingLastPathComponent().appendingPathComponent("stopped")
        try await until { FileManager.default.fileExists(atPath: stopped.path) }
        try require(stalled.count == 1)
        print("PASS WorkspaceAPI range, commit, checksum, status, length and redirect checks")
    }
}
