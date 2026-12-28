import FileProvider
import Foundation

private typealias Identifier = NSFileProviderItemIdentifier

/// Errors returned to File Provider must leave a pending save recoverable.
func providerFailure(_ error: Error) -> Error {
    if error is CancellationError || (error as? URLError)?.code == .cancelled {
        return CocoaError(.userCancelled)
    }
    if (error as NSError).domain == NSFileProviderErrorDomain || error is CocoaError { return error }
    if error is URLError { return NSFileProviderError(.serverUnreachable) }
    switch (error as? AstraError)?.status {
    case 401: return NSFileProviderError(.notAuthenticated)
    case 403: return CocoaError(.fileWriteNoPermission)
    case 413, 507: return NSFileProviderError(.insufficientQuota)
    case 429, 500, 502, 503, 504: return NSFileProviderError(.serverUnreachable)
    default: return NSFileProviderError(.cannotSynchronize)
    }
}

struct AstraProviderVersion: Equatable, Sendable {
    let content, metadata: Data
    init(_ version: NSFileProviderItemVersion) {
        content = version.contentVersion
        metadata = version.metadataVersion
    }
}

struct AstraProviderEdit: Sendable {
    let parent: NSFileProviderItemIdentifier
    let name: String
    let directory: Bool
    let contents: URL?
    let fields: NSFileProviderItemFields
}

struct AstraProviderResult: Sendable {
    let item: AstraProviderItem
    let pending: NSFileProviderItemFields
}

/// One queue per domain. A suspended network call must not let a later
/// refresh publish an older index or invalidate the identity of a local move.
actor AstraProviderWriter {
    let index: AstraProviderIndex
    private let branch: String
    private let api: WorkspaceAPI
    private let persist: @Sendable (Data) throws -> Void
    private let notify: @Sendable () -> Void
    private var active = false
    private var dirty = false
    private var waiting: [CheckedContinuation<Void, Never>] = []

    init(api: WorkspaceAPI, branch: String, index: AstraProviderIndex,
         persist: @escaping @Sendable (Data) throws -> Void,
         notify: @escaping @Sendable () -> Void) {
        self.api = api
        self.branch = branch
        self.index = index
        self.persist = persist
        self.notify = notify
    }

    private func acquire() async {
        if !active { active = true; return }
        await withCheckedContinuation { waiting.append($0) }
    }

    private func release() {
        if waiting.isEmpty { active = false } else { waiting.removeFirst().resume() }
    }

    private func flush() throws {
        if dirty {
            try persist(index.archive())
            dirty = false
            notify()
        }
    }

    @discardableResult
    private func install(_ tip: String, base: String, renames: [String: String] = [:]) async throws -> AstraProviderSnapshot {
        let next = try await api.tree(tip)
        let frame = try index.apply(next, from: base, renames: renames)
        dirty = true
        try flush()
        return frame
    }

    private func latest() async throws -> AstraProviderSnapshot {
        try Task.checkCancellation()
        try flush()
        let current = index.snapshot()
        let tip = try await api.head(branch)
        if tip == current.tree.commit { return current }
        return try await install(tip, base: current.tree.commit)
    }

    func refresh() async throws {
        await acquire()
        defer { release() }
        _ = try await latest()
    }

    private func begin() async throws -> (AstraProviderSnapshot, Access) {
        try Task.checkCancellation()
        let policy = try await api.access()
        guard validBranch(branch), policy.writable(branch), policy.max_upload >= 0,
              policy.subtree.map(validPath) ?? true else { throw CocoaError(.fileWriteNoPermission) }
        let frame = try await latest()
        try Task.checkCancellation()
        return (frame, policy)
    }

    private func check(_ path: String, access: Access) throws {
        guard validPath(path) else { throw CocoaError(.fileWriteInvalidFileName) }
        if let scope = access.subtree, !path.utf8.starts(with: (scope + "/").utf8) {
            throw CocoaError(.fileWriteNoPermission)
        }
    }

    private func destination(_ parentID: Identifier, _ name: String, frame: AstraProviderSnapshot,
                             policy: Access, existing: AstraProviderItem? = nil) throws -> String {
        guard validPath(name), !name.contains("/"), !name.utf8.contains(47) else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        let parent = try frame.item(parentID)
        guard parent.entry.isFolder, parent.capabilities.contains(.allowsAddingSubItems) else {
            throw CocoaError(.fileWriteNoPermission)
        }
        let path = parent.entry.path.isEmpty ? name : parent.entry.path + "/" + name
        try check(path, access: policy)
        if let existing, existing.entry.path.utf8.elementsEqual(path.utf8) { return path }
        if existing?.entry.isFolder == true,
           path.utf8.starts(with: ((existing?.entry.path ?? "") + "/").utf8) {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        // Check aliases against all rows, even symlinks hidden from Finder.
        let posix = Locale(identifier: "en_US_POSIX")
        let folded = path.folding(options: .caseInsensitive, locale: posix)
        for row in frame.tree.entries where row.path.folding(options: .caseInsensitive, locale: posix) == folded {
            if let existing, row.path.utf8.elementsEqual(existing.entry.path.utf8) { continue }
            guard let occupant = try? frame.item(path: row.path) else { throw CocoaError(.fileWriteNoPermission) }
            throw NSError.fileProviderErrorForCollision(with: occupant)
        }
        return path
    }

    private func upload(_ url: URL, to path: String, base: String, policy: Access,
                        movingFrom: String? = nil, progress: Progress) async throws -> String {
        guard url.isFileURL, !url.hasDirectoryPath else { throw CocoaError(.fileReadInvalidFileName) }
        return try await api.upload(url, remote: path, branch: branch, base: base, limit: policy.max_upload,
                                    movingFrom: movingFrom, message: "Save Finder file") {
            done, size, hashing in
            let total = min(Int64.max / 2, max(1, size))
            progress.totalUnitCount = total * 2
            progress.completedUnitCount = min(done, total) + (hashing ? 0 : total)
        }
    }

    func create(_ edit: AstraProviderEdit, progress: Progress) async throws -> AstraProviderResult {
        await acquire()
        defer { release() }
        let (frame, access) = try await begin()
        let path = try destination(edit.parent, edit.name, frame: frame, policy: access)
        let base = frame.tree.commit
        let tip: String
        if edit.directory && edit.contents == nil {
            tip = try await api.apply(.makeDirectory(path), branch: branch, base: base)
        } else if !edit.directory, let contents = edit.contents {
            tip = try await upload(contents, to: path, base: base, policy: access, progress: progress)
        } else {
            // A missing stream on reimport is not permission to truncate.
            throw NSFileProviderError(.cannotSynchronize)
        }
        let result = try await install(tip, base: base).item(path: path)
        guard result.entry.isFolder == edit.directory else { throw NSFileProviderError(.cannotSynchronize) }
        return AstraProviderResult(item: result, pending: edit.fields.subtracting([.contents, .filename, .parentItemIdentifier]))
    }

    func modify(_ id: NSFileProviderItemIdentifier, version: AstraProviderVersion,
                edit: AstraProviderEdit, progress: Progress) async throws -> AstraProviderResult {
        await acquire()
        defer { release() }
        let (frame, access) = try await begin()
        guard let current = try? frame.item(id) else {
            // Never let a missing remote item discard an unsaved local change.
            throw NSFileProviderError(.cannotSynchronize)
        }
        let source = current.entry.path
        try check(source, access: access)
        guard AstraProviderVersion(current.itemVersion) == version, edit.directory == current.entry.isFolder else {
            // Leave the local edit pending. Never replace the new remote bytes
            // or acknowledge a stale write with the unmodified remote item.
            throw NSFileProviderError(.cannotSynchronize)
        }
        let base = frame.tree.commit
        let next: AstraProviderSnapshot
        var pending = edit.fields
        let relocating = !pending.intersection([.filename, .parentItemIdentifier]).isEmpty
        var target = source
        if relocating {
            let parent = pending.contains(.parentItemIdentifier) ? edit.parent : current.parentItemIdentifier
            let name = pending.contains(.filename) ? edit.name : current.entry.name
            guard current.capabilities.contains(.allowsRenaming),
                  current.capabilities.contains(.allowsReparenting) else { throw CocoaError(.fileWriteNoPermission) }
            target = try destination(parent, name, frame: frame, policy: access, existing: current)
            pending.subtract([.filename, .parentItemIdentifier])
        }
        let moved = !target.utf8.elementsEqual(source.utf8)
        let renames = moved ? [source: target] : [:]
        if pending.contains(.contents) {
            guard current.entry.isFile, current.capabilities.contains(.allowsWriting), let url = edit.contents
            else { throw NSFileProviderError(.cannotSynchronize) }
            // Never expose new bytes with the old extension to another machine.
            let tip = try await upload(url, to: target, base: base, policy: access,
                                       movingFrom: moved ? source : nil, progress: progress)
            pending.remove(.contents)
            next = try await install(tip, base: base, renames: renames)
        } else if moved {
            let tip = try await api.apply(.rename(source, target), branch: branch, base: base)
            next = try await install(tip, base: base, renames: renames)
        } else {
            // Unsupported attributes remain local and are reported as pending.
            next = frame
        }
        return AstraProviderResult(item: try next.item(id), pending: pending)
    }

    func remove(_ id: NSFileProviderItemIdentifier, version: AstraProviderVersion) async throws {
        await acquire()
        defer { release() }
        let (frame, access) = try await begin()
        // File Provider considers deletion idempotent. A replacement has a
        // different identifier or version and must never be removed on replay.
        guard let item = try? frame.item(id) else { return }
        guard version == AstraProviderVersion(item.itemVersion) else {
            throw NSError.fileProviderErrorForRejectedDeletion(of: item)
        }
        let path = item.entry.path
        try check(path, access: access)
        if item.entry.isFolder, frame.tree.entries.contains(where: { $0.path.utf8.starts(with: (path + "/").utf8) }) {
            throw NSFileProviderError(.directoryNotEmpty)
        }
        guard item.capabilities.contains(.allowsDeleting) else {
            throw NSError.fileProviderErrorForRejectedDeletion(of: item)
        }
        let tip = try await api.apply(.remove(path), branch: branch, base: frame.tree.commit)
        let result = try await install(tip, base: frame.tree.commit)
        guard (try? result.item(id)) == nil else { throw NSFileProviderError(.cannotSynchronize) }
    }
}
