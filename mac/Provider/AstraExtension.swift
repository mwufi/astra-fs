import Darwin
import FileProvider
import Foundation
import UniformTypeIdentifiers

private typealias ID = NSFileProviderItemIdentifier

/// One-shot Objective-C callback. Only the single task created by perform
/// invokes the closure. All arguments to the task are immutable Swift values.
private struct Callback<Value>: @unchecked Sendable {
    let deliver: (Result<Value, Error>) -> Void
}

private final class Requests: @unchecked Sendable {
    private let lock = NSLock()
    private var jobs: [UUID: Progress] = [:]
    private var ended = false

    var invalid: Bool { lock.withLock { ended } }

    func cancel() {
        let pending = lock.withLock {
            ended = true
            let copy = jobs
            jobs.removeAll()
            return copy
        }
        for job in pending.values { job.cancel() }
    }

    func start(_ action: (@escaping @Sendable () -> Void) -> Progress) -> Progress {
        let ticket = UUID()
        // Completion can be synchronous or race with returning the Progress.
        lock.withLock { jobs[ticket] = Progress(totalUnitCount: 1) }
        let work = action { [weak self] in
            _ = self?.lock.withLock { self?.jobs.removeValue(forKey: ticket) }
        }
        let cancelling = lock.withLock {
            guard !ended else { jobs.removeValue(forKey: ticket); return true }
            if jobs[ticket] != nil { jobs[ticket] = work }
            return false
        }
        if cancelling { work.cancel() }
        return work
    }

    func perform<Value: Sendable>(
        _ action: @escaping @Sendable (Progress) async throws -> Value,
        completion: @escaping (Result<Value, Error>) -> Void
    ) -> Progress {
        let callback = Callback(deliver: completion)
        return start { done in
            let progress = Progress(totalUnitCount: 1)
            let worker = Task.detached(priority: .userInitiated) { [self] in
                let result: Result<Value, Error>
                do {
                    if invalid { throw CancellationError() }
                    try Task.checkCancellation()
                    result = .success(try await action(progress))
                } catch { result = .failure(providerFailure(error)) }
                // A remote receipt remains valid even if cancellation raced it.
                progress.completedUnitCount = max(1, progress.totalUnitCount)
                done()
                callback.deliver(result)
            }
            progress.isCancellable = true
            progress.cancellationHandler = { worker.cancel() }
            return progress
        }
    }
}

/// A working set notification can arrive on a long-lived enumerator. Refresh
/// it before computing the diff, even if the provider process was suspended.
private final class LiveEnumerator: NSObject, NSFileProviderEnumerator {
    private let cursor: AstraProviderEnumerator
    private let writer: AstraProviderWriter
    private let work = Requests()
    init(_ cursor: AstraProviderEnumerator, writer: AstraProviderWriter) {
        self.cursor = cursor
        self.writer = writer
    }
    func invalidate() { work.cancel(); cursor.invalidate() }

    func currentSyncAnchor(completionHandler: @escaping (NSFileProviderSyncAnchor?) -> Void) {
        cursor.currentSyncAnchor(completionHandler: completionHandler)
    }

    func enumerateItems(for observer: NSFileProviderEnumerationObserver, startingAt page: NSFileProviderPage) {
        cursor.enumerateItems(for: observer, startingAt: page)
    }

    func enumerateChanges(for observer: NSFileProviderChangeObserver, from anchor: NSFileProviderSyncAnchor) {
        _ = work.perform({ [writer] _ in try await writer.refresh() }) { [cursor] result in
            switch result {
            case .success: cursor.enumerateChanges(for: observer, from: anchor)
            case .failure(let error): observer.finishEnumeratingWithError(error)
            }
        }
    }
}

/// After initialization only the writer's serialized notification callback
/// uses this manager. FileProvider's Objective-C type has no Sendable annotation.
private struct ChangeSignal: @unchecked Sendable {
    let manager: NSFileProviderManager
    func send() { manager.signalEnumerator(for: .workingSet) { _ in } }
}

private struct Session: Sendable {
    let writer: AstraProviderWriter
    let handler: AstraFetchHandler
    var index: AstraProviderIndex { writer.index }

    init(store: AstraDomainStore, id: String, temporary: URL, changed: @escaping @Sendable () -> Void) throws {
        let (account, api, index, url, lease) = try store.open(id)
        let scratch = temporary.appendingPathComponent("astra-" + id, isDirectory: true)
        if mkdir(scratch.path, 0o700) != 0, errno != EEXIST { throw CocoaError(.fileWriteUnknown) }
        var info = stat()
        guard lstat(scratch.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == getuid(), info.st_mode & 0o077 == 0 else { throw CocoaError(.fileReadNoPermission) }
        try AstraFetchHandler.reclaimAfterRestart(in: scratch)
        writer = AstraProviderWriter(api: api, branch: account.branch, index: index,
                                     persist: { bytes in
            try withExtendedLifetime(lease) { try bytes.write(to: url, options: .atomic) }
        }, notify: changed)
        handler = AstraFetchHandler(source: api, temporaryDirectory: scratch) { item, version in
            try withExtendedLifetime(lease) { try index.item(item, matching: version) }
        }
    }

    static func live(_ domain: NSFileProviderDomain) throws -> Self {
        guard let manager = NSFileProviderManager(for: domain) else {
            throw NSFileProviderError(.providerNotFound)
        }
        let signal = ChangeSignal(manager: manager)
        return try Self(store: .shared(), id: domain.identifier.rawValue,
                        temporary: manager.temporaryDirectoryURL(), changed: { signal.send() })
    }

    /// File Provider may suspend or terminate the extension at any time.
    /// Poll only while it is alive. A host refresh signals the working set.
    func observe() -> Task<Void, Never> {
        Task.detached(priority: .utility) { [writer] in
            while !Task.isCancelled {
                var seconds = 20
                do { try await writer.refresh() } catch { seconds = 90 }
                do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
            }
        }
    }
}

private extension AstraProviderEdit {
    init(_ item: NSFileProviderItem, _ fields: NSFileProviderItemFields, _ url: URL?) throws {
        guard let type = item.contentType, !type.conforms(to: .symbolicLink), (item.symlinkTargetPath ?? nil) == nil else {
            throw CocoaError(.featureUnsupported)
        }
        self.init(parent: item.parentItemIdentifier, name: item.filename, directory: type.conforms(to: .directory),
                  contents: url, fields: fields)
    }
}

@objc(AstraLocationsExtension)
final class AstraLocationsExtension: NSObject, NSFileProviderReplicatedExtension, NSFileProviderPartialContentFetching {
    private let lifecycle = NSLock()
    private var session: Result<Session, Error>
    private let work = Requests()
    private let refresh: Task<Void, Never>?

    required init(domain: NSFileProviderDomain) {
        session = Result { try Session.live(domain) }
        refresh = (try? session.get())?.observe()
        super.init()
    }

    #if ASTRA_TEST
    init(store: AstraDomainStore, id: String, temporary: URL, changed: @escaping @Sendable () -> Void) {
        session = Result { try Session(store: store, id: id, temporary: temporary, changed: changed) }
        refresh = nil
        super.init()
    }
    #endif

    deinit { invalidate() }
    func invalidate() {
        refresh?.cancel()
        work.cancel()
        lifecycle.withLock { session = .failure(CancellationError()) }
    }

    private func active() throws -> Session {
        if work.invalid { throw CancellationError() }
        return try lifecycle.withLock { try session.get() }
    }

    func item(for identifier: NSFileProviderItemIdentifier, request: NSFileProviderRequest,
              completionHandler: @escaping (NSFileProviderItem?, Error?) -> Void) -> Progress {
        do { completionHandler(try active().index.item(identifier), nil) }
        catch { completionHandler(nil, providerFailure(error)) }
        return Progress(totalUnitCount: 0)
    }

    func enumerator(for id: NSFileProviderItemIdentifier, request: NSFileProviderRequest) throws -> NSFileProviderEnumerator {
        do {
            let client = try active()
            return LiveEnumerator(try client.index.enumerator(for: id), writer: client.writer)
        } catch { throw providerFailure(error) }
    }

    func fetchContents(for id: NSFileProviderItemIdentifier, version: NSFileProviderItemVersion?,
                       request: NSFileProviderRequest,
                       completionHandler: @escaping (URL?, NSFileProviderItem?, Error?) -> Void) -> Progress {
        do {
            let handler = try active().handler
            return work.start { done in
                handler.fetchContents(for: id, version: version, request: request) { url, item, error in
                    done()
                    completionHandler(url, item, error)
                }
            }
        } catch {
            completionHandler(nil, nil, providerFailure(error))
            return Progress(totalUnitCount: 0)
        }
    }

    func fetchPartialContents(for id: NSFileProviderItemIdentifier, version: NSFileProviderItemVersion,
                              request: NSFileProviderRequest, minimalRange: NSRange, aligningTo alignment: Int,
                              options: NSFileProviderFetchContentsOptions,
                              completionHandler: @escaping AstraFetchHandler.Reply) -> Progress {
        do {
            let handler = try active().handler
            return work.start { done in
                handler.fetchPartialContents(for: id, version: version, request: request, minimalRange: minimalRange,
                                             aligningTo: alignment, options: options) { url, item, range, flags, error in
                    done()
                    completionHandler(url, item, range, flags, error)
                }
            }
        } catch {
            completionHandler(nil, nil, NSRange(), [], providerFailure(error))
            return Progress(totalUnitCount: 0)
        }
    }

    private typealias Reply = (NSFileProviderItem?, NSFileProviderItemFields, Bool, Error?) -> Void

    private func submit(_ item: NSFileProviderItem, fields: NSFileProviderItemFields, contents: URL?,
                        version: AstraProviderVersion?, reply: @escaping Reply) -> Progress {
        do {
            let writer = try active().writer
            let id = item.itemIdentifier
            let edit = try AstraProviderEdit(item, fields, contents)
            return work.perform({ progress in
                if let version { return try await writer.modify(id, version: version, edit: edit, progress: progress) }
                return try await writer.create(edit, progress: progress)
            }) { result in
                switch result {
                case .success(let result): reply(result.item, result.pending, false, nil)
                case .failure(let error): reply(nil, fields, false, error)
                }
            }
        } catch {
            reply(nil, fields, false, providerFailure(error))
            return Progress(totalUnitCount: 0)
        }
    }

    func createItem(basedOn itemTemplate: NSFileProviderItem, fields: NSFileProviderItemFields, contents url: URL?,
                    options: NSFileProviderCreateItemOptions, request: NSFileProviderRequest,
                    completionHandler: @escaping (NSFileProviderItem?, NSFileProviderItemFields, Bool, Error?) -> Void) -> Progress {
        submit(itemTemplate, fields: fields, contents: url, version: nil, reply: completionHandler)
    }

    func modifyItem(_ item: NSFileProviderItem, baseVersion version: NSFileProviderItemVersion,
                    changedFields fields: NSFileProviderItemFields, contents url: URL?,
                    options: NSFileProviderModifyItemOptions, request: NSFileProviderRequest,
                    completionHandler: @escaping (NSFileProviderItem?, NSFileProviderItemFields, Bool, Error?) -> Void) -> Progress {
        submit(item, fields: fields, contents: url, version: .init(version), reply: completionHandler)
    }

    func deleteItem(identifier: NSFileProviderItemIdentifier, baseVersion version: NSFileProviderItemVersion,
                    options: NSFileProviderDeleteItemOptions, request: NSFileProviderRequest,
                    completionHandler: @escaping (Error?) -> Void) -> Progress {
        let expected = AstraProviderVersion(version)
        let current = lifecycle.withLock { session }
        return work.perform({ _ in
            try await current.get().writer.remove(identifier, version: expected)
        }) { result in
            switch result {
            case .success: completionHandler(nil)
            case .failure(let error): completionHandler(error)
            }
        }
    }
}
