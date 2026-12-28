// No provider registration or I/O. One index per workspace + domain + ref.
import CryptoKit
import FileProvider
import Foundation
import UniformTypeIdentifiers

private typealias ID = NSFileProviderItemIdentifier

private func hashFields(_ fields: String...) -> Data {
    // Components are NUL-free. Preserve the gateway's exact UTF-8 spelling.
    Data(SHA256.hash(data: Data(fields.joined(separator: "\0").utf8)))
}

private func key(_ path: String) -> Data { Data(path.utf8) }

private func under(_ path: String, _ folder: String) -> Bool {
    folder.isEmpty || path.utf8.starts(with: (folder + "/").utf8)
}

private func grant(_ access: Access?, ref: String, entry: RemoteFile,
                   blocked: Bool, hasChildren: Bool) -> NSFileProviderItemCapabilities {
    var result: NSFileProviderItemCapabilities = .allowsReading
    guard let access, validBranch(ref), access.writable(ref), access.max_upload >= 0 else { return result }
    let bound = access.subtree ?? ""
    guard access.subtree == nil || validPath(bound) else { return result }
    let boundary = key(entry.path) == key(bound)
    guard boundary || under(entry.path, bound) else { return result }
    // Capabilities are advisory. On mutation validate *both* paths against a
    // fresh grant and use the pinned commit as the gateway precondition.
    if entry.isFolder {
        if entry.path.utf8.count <= 4093 { result.insert(.allowsAddingSubItems) }
    } else if !boundary, let size = entry.size, size <= access.max_upload {
        result.insert(.allowsWriting)
    }
    if !boundary && !blocked {
        result.formUnion([.allowsRenaming, .allowsReparenting])
        if !hasChildren { result.insert(.allowsDeleting) }
    }
    return result
}

final class AstraProviderItem: NSObject, NSFileProviderItem, @unchecked Sendable {
    let entry: RemoteFile
    let commit: String
    let itemIdentifier: NSFileProviderItemIdentifier
    let parentItemIdentifier: NSFileProviderItemIdentifier
    let filename: String
    let capabilities: NSFileProviderItemCapabilities
    let itemVersion: NSFileProviderItemVersion
    var documentSize: NSNumber? { entry.isFile ? entry.size.map(NSNumber.init(value:)) : nil }
    var contentModificationDate: Date? { itemIdentifier == .rootContainer ? nil : entry.modified }
    var contentType: UTType {
        if entry.isFolder { return .folder }
        // Never present a regular file as a directory, package or symlink.
        guard !entry.ext.isEmpty, let type = UTType(filenameExtension: entry.ext), !type.isDynamic,
              type.conforms(to: .data), !type.conforms(to: .directory), !type.conforms(to: .application),
              !type.conforms(to: .symbolicLink), !type.conforms(to: .aliasFile) else { return .data }
        return type
    }

    fileprivate init(entry: RemoteFile, commit: String, id: ID, parent: ID,
                     capabilities: NSFileProviderItemCapabilities) {
        self.entry = entry
        self.commit = commit
        self.itemIdentifier = id
        self.parentItemIdentifier = parent
        self.filename = id == .rootContainer ? "Astra FS" : entry.name
        self.capabilities = capabilities
        // A commit alone would redownload every file on an unrelated edit.
        // Older gateways lack content_id. Never stitch ranges across such pins.
        let content = entry.isFolder ? Data([1]) :
            hashFields(entry.content_id ?? "pin:" + commit, String(entry.size ?? -1))
        let metadata = hashFields(filename, parent.rawValue, entry.kind, String(entry.mode),
                                  String(entry.mtime), String(capabilities.rawValue))
        self.itemVersion = NSFileProviderItemVersion(contentVersion: content, metadataVersion: metadata)
        super.init()
    }
}

// The in-memory view is immutable. Callers can retain it across async reads
// and writes without holding a lock or accidentally mixing branch revisions.
struct AstraProviderSnapshot: Sendable {
    let tree: FileTree
    fileprivate let stamp: UUID
    fileprivate let byID: [ID: AstraProviderItem]
    private let paths: [Data: ID]

    func item(_ identifier: NSFileProviderItemIdentifier) throws -> AstraProviderItem {
        guard let item = byID[identifier] else {
            throw NSError.fileProviderErrorForNonExistentItem(withIdentifier: identifier)
        }
        return item
    }

    func item(path: String) throws -> AstraProviderItem {
        guard let id = paths[key(path)] else { throw NSFileProviderError(.noSuchItem) }
        return try item(id)
    }

    fileprivate init(tree: FileTree, stamp: UUID, ref: String, access: Access?,
                     retained: [Data: ID], restoring: Bool = false) throws {
        self.tree = try tree.validated(ref: ref)
        self.stamp = stamp
        var ids: [Data: ID] = [Data(): .rootContainer]
        var folded = Set<String>()
        var blocked = Set<Data>()
        var nonempty = Set<Data>()
        let locale = Locale(identifier: "en_US_POSIX")
        for row in tree.entries {
            nonempty.insert(key(row.parent))
            // Swift String equality is canonical. Never let an alternate
            // spelling select a different server object on a Mac volume.
            let components = row.path.utf8.split(separator: 47, omittingEmptySubsequences: false)
            guard components.last?.elementsEqual(row.name.utf8) == true,
                  folded.insert(row.path.folding(options: .caseInsensitive, locale: locale)).inserted else {
                throw AstraError("Ambiguous name in the Finder tree.")
            }
            if row.kind == "link" {
                // No link targets in /v1/tree. Do not fabricate their bytes
                // or let a recursive operation affect these unseen children.
                var parent = row.parent
                while !parent.isEmpty {
                    blocked.insert(key(parent))
                    parent = (parent as NSString).deletingLastPathComponent
                }
                continue
            }
            let path = key(row.path)
            if restoring && retained[path] == nil { throw AstraError("Missing saved identity.") }
            ids[path] = retained[path] ?? ID(UUID().uuidString)
        }
        let root = RemoteFile(path: "", kind: "dir", mtime: 0, mode: 0o700, size: nil)
        var items: [ID: AstraProviderItem] = [:]
        for row in [root] + tree.entries where row.kind != "link" {
            guard let identifier = ids[key(row.path)], items[identifier] == nil,
                  let parent = ids[key(row.parent)] else { throw AstraError("Invalid Finder hierarchy.") }
            let policy = grant(access, ref: ref, entry: row, blocked: blocked.contains(key(row.path)),
                               hasChildren: nonempty.contains(key(row.path)))
            items[identifier] = AstraProviderItem(entry: row, commit: tree.commit, id: identifier,
                                                  parent: parent, capabilities: policy)
        }
        for row in tree.entries where ids[key(row.parent)] == nil {
            throw AstraError("Missing exact parent spelling.")
        }
        self.byID = items
        self.paths = ids
    }

    // Apply only explicit, authoritative move receipts. Equal content IDs
    // can describe many unrelated copies. Absent a receipt, use delete + add.
    fileprivate func carried(into tree: FileTree, moves: [String: String]) throws -> [Data: ID] {
        let incoming = Dictionary(uniqueKeysWithValues: tree.entries.map { (key($0.path), $0.kind) })
        var checked: [(String, String)] = []
        for (source, dest) in moves {
            guard validPath(source), validPath(dest), key(source) != key(dest),
                  !under(source, dest), !under(dest, source),
                  let old = try? item(path: source), incoming[key(dest)] == old.entry.kind,
                  !checked.contains(where: { a, b in
                      under(a, source) || under(source, a) || under(b, dest) || under(dest, b)
                          || key(b) == key(dest)
                  })
            else { throw AstraError("Invalid or overlapping move receipts.") }
            checked.append((source, dest))
        }
        var keep: [Data: ID] = [:]
        for (id, old) in byID where id != .rootContainer {
            let path = old.entry.path
            let target: Data
            if let (source, dest) = checked.first(where: { key(path) == key($0.0) || under(path, $0.0) }) {
                target = key(dest) + Data(path.utf8.dropFirst(source.utf8.count))
            } else {
                // The destination's former occupant has been replaced.
                if checked.contains(where: { key(path) == key($0.1) || under(path, $0.1) }) { continue }
                target = key(path)
            }
            if incoming[target] == old.entry.kind { keep[target] = id }
        }
        return keep
    }
}

private struct SavedRow: Codable {
    let path: String
    let kind: String
    let mtime: Int64
    let mode: Int
    let size: Int64?
    let contentID: String?
    let identity: UUID?

    var entry: RemoteFile {
        RemoteFile(path: path, kind: kind, mtime: mtime, mode: mode, size: size, content_id: contentID)
    }
}

private struct SavedFrame: Codable {
    let stamp: UUID
    let commit: String
    let rows: [SavedRow]
}

private struct Archive: Codable {
    let version: Int
    let scope: Data
    let policy: Data
    let frames: [SavedFrame]
}

final class AstraProviderIndex: @unchecked Sendable {
    private let lock = NSLock()
    private let ref: String
    private let access: Access?
    private let scope: Data
    private let policy: Data
    private let limit: Int
    private var history: [AstraProviderSnapshot]

    private static func binding(_ scope: String, _ ref: String, _ access: Access?, _ limit: Int)
        throws -> (Data, Data) {
        guard !scope.isEmpty, !scope.contains("\0"), validBranch(ref) || validID(ref),
              (2...64).contains(limit) else { throw AstraError("Invalid Finder index settings.") }
        let policy = hashFields(access?.branch ?? "", access?.subtree.map { "path:" + $0 } ?? "all",
                                String(access?.max_upload ?? -1))
        return (hashFields(scope, ref), policy)
    }

    init(scope: String, ref: String, tree: FileTree, access: Access? = nil, historyLimit: Int = 8) throws {
        (self.scope, self.policy) = try Self.binding(scope, ref, access, historyLimit)
        self.ref = ref
        self.access = access
        self.limit = historyLimit
        self.history = [try AstraProviderSnapshot(tree: tree, stamp: UUID(), ref: ref,
                                                  access: access, retained: [:])]
    }

    // The caller owns private, atomic persistence. The archive contains
    // potentially sensitive paths, never endpoint URLs or credentials.
    init(scope: String, ref: String, archive: Data, access: Access? = nil, historyLimit: Int = 8) throws {
        let state = try JSONDecoder().decode(Archive.self, from: archive)
        let (binding, policy) = try Self.binding(scope, ref, access, historyLimit)
        guard state.version == 1, state.scope == binding, (1...64).contains(state.frames.count),
              Set(state.frames.map(\.stamp)).count == state.frames.count else {
            throw AstraError("Wrong or damaged Finder index.")
        }
        self.scope = binding
        self.policy = policy
        self.ref = ref
        self.access = access
        self.limit = historyLimit
        // A new grant can change capabilities without changing a branch.
        // Keep identities, require the consumer to refresh stale metadata.
        let samePolicy = state.policy == policy
        self.history = try state.frames.suffix(samePolicy ? historyLimit : 1).map { frame in
            let tree = FileTree(commit: frame.commit, entries: frame.rows.map(\.entry))
            var ids: [Data: ID] = [:]
            for row in frame.rows {
                guard (row.kind == "link") == (row.identity == nil) else {
                    throw AstraError("Damaged Finder identity.")
                }
                if let id = row.identity { ids[key(row.path)] = ID(id.uuidString) }
            }
            return try AstraProviderSnapshot(tree: tree, stamp: samePolicy ? frame.stamp : UUID(),
                                             ref: ref, access: access, retained: ids, restoring: true)
        }
    }

    func archive() throws -> Data {
        let frames = try retained().map { frame in
            let rows = try frame.tree.entries.map { row in
                let identity = row.kind == "link" ? nil : UUID(uuidString: try frame.item(path: row.path).itemIdentifier.rawValue)
                return SavedRow(path: row.path, kind: row.kind, mtime: row.mtime, mode: row.mode,
                                size: row.size, contentID: row.content_id, identity: identity)
            }
            return SavedFrame(stamp: frame.stamp, commit: frame.tree.commit, rows: rows)
        }
        return try JSONEncoder().encode(Archive(version: 1, scope: scope, policy: policy, frames: frames))
    }

    fileprivate func retained() -> [AstraProviderSnapshot] {
        lock.lock()
        defer { lock.unlock() }
        return history
    }

    func snapshot() -> AstraProviderSnapshot { retained().last! }
    func item(_ identifier: NSFileProviderItemIdentifier) throws -> AstraProviderItem { try snapshot().item(identifier) }
    func item(path: String) throws -> AstraProviderItem { try snapshot().item(path: path) }

    // A versioned read can finish from a retained immutable tree. The live
    // branch may already have a different occupant at the original path.
    @available(macOS 12.3, *)
    func item(_ identifier: NSFileProviderItemIdentifier,
              matching version: NSFileProviderItemVersion?) throws -> AstraProviderItem {
        guard let version else { return try item(identifier) }
        for frame in retained().reversed() {
            if let item = frame.byID[identifier],
               item.itemVersion.contentVersion == version.contentVersion,
               item.itemVersion.metadataVersion == version.metadataVersion { return item }
        }
        throw NSFileProviderError(.versionNoLongerAvailable)
    }

    @discardableResult
    func apply(_ tree: FileTree, from expected: String, renames: [String: String] = [:]) throws -> AstraProviderSnapshot {
        let previous = snapshot()
        guard previous.tree.commit == expected else { throw AstraError("Finder head changed.") }
        let tree = try tree.validated(ref: ref)
        if tree.commit == expected {
            guard renames.isEmpty, previous.tree.entries == tree.entries,
                  zip(previous.tree.entries, tree.entries).allSatisfy({ key($0.path) == key($1.path) })
            else { throw AstraError("Content changed under a pinned commit.") }
            return previous
        }
        let keep = try previous.carried(into: tree, moves: renames)
        let next = try AstraProviderSnapshot(tree: tree, stamp: UUID(), ref: ref, access: access, retained: keep)
        lock.lock()
        defer { lock.unlock() }
        guard history.last?.stamp == previous.stamp else { throw AstraError("Finder head changed.") }
        history.append(next)
        if history.count > limit { history.removeFirst(history.count - limit) }
        return next
    }

    func enumerator(for identifier: NSFileProviderItemIdentifier) throws -> AstraProviderEnumerator {
        if identifier == .trashContainer { throw CocoaError(.featureUnsupported) }
        if identifier != .workingSet { _ = try item(identifier) }
        return AstraProviderEnumerator(index: self, id: identifier)
    }
}

private struct Cursor: Codable {
    enum Kind: String, Codable { case name, date, changes }
    let kind: Kind
    let owner: Data
    let start: UUID
    let end: UUID?
    let offset: Int

    func data() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let payload = try encoder.encode(self)
        // Detect accidental corruption (including plausible bit-flipped
        // offsets) before using a persisted system cursor.
        let bytes = Data(SHA256.hash(data: payload)) + payload
        guard bytes.count <= 500 else { throw NSFileProviderError(.syncAnchorExpired) }
        return bytes
    }
}

private enum Change {
    case remove(ID)
    case update(AstraProviderItem)
}

final class AstraProviderEnumerator: NSObject, NSFileProviderEnumerator, @unchecked Sendable {
    private let index: AstraProviderIndex
    private let container: ID
    private let owner: Data
    private let lock = NSLock()
    private var invalidated = false
    private var initial: UUID?
    private var listing: (UUID, Cursor.Kind, [AstraProviderItem])?
    private var changes: (UUID, UUID, [Change])?

    fileprivate init(index: AstraProviderIndex, id: ID) {
        self.index = index
        self.container = id
        self.owner = hashFields(id.rawValue)
        super.init()
    }

    func invalidate() {
        lock.lock()
        defer { lock.unlock() }
        invalidated = true
        listing = nil
        changes = nil
    }

    func currentSyncAnchor(completionHandler: @escaping (NSFileProviderSyncAnchor?) -> Void) {
        let stamp = index.snapshot().stamp
        lock.lock()
        let active = !invalidated
        initial = stamp
        lock.unlock()
        let token = Cursor(kind: .changes, owner: owner, start: stamp, end: nil, offset: 0)
        completionHandler(active ? try? NSFileProviderSyncAnchor(token.data()) : nil)
    }

    private func decode(_ data: Data) throws -> Cursor {
        guard (33...500).contains(data.count),
              SHA256.hash(data: data.dropFirst(32)).elementsEqual(data.prefix(32)),
              let token = try? JSONDecoder().decode(Cursor.self, from: data.dropFirst(32)),
              token.owner == owner, token.offset >= 0 else { throw NSFileProviderError(.syncAnchorExpired) }
        return token
    }

    private func visible(_ item: AstraProviderItem, in frame: AstraProviderSnapshot) -> Bool {
        if container == .workingSet { return item.itemIdentifier != .rootContainer }
        if frame.byID[container]?.entry.isFile == true { return item.itemIdentifier == container }
        return item.itemIdentifier != .rootContainer && item.parentItemIdentifier == container
    }

    // Only construct one sorted listing per page sequence, never reuse an
    // offset on a newer head. Independent enumerators may resume old tokens.
    private func page(_ page: NSFileProviderPage, limit: Int) throws -> ([AstraProviderItem], NSFileProviderPage?) {
        lock.lock()
        defer { lock.unlock() }
        guard !invalidated else { throw CocoaError(.userCancelled) }
        let frames = index.retained()
        let token: Cursor
        let date = page.rawValue == NSFileProviderPage.initialPageSortedByDate as Data
        if date || page.rawValue == NSFileProviderPage.initialPageSortedByName as Data {
            token = Cursor(kind: date ? .date : .name, owner: owner,
                           start: initial ?? frames.last!.stamp, end: nil, offset: 0)
            initial = nil
        } else {
            token = try decode(page.rawValue)
            guard token.kind != .changes, token.end == nil, token.offset > 0 else {
                throw NSFileProviderError(.syncAnchorExpired)
            }
        }
        guard let frame = frames.first(where: { $0.stamp == token.start }) else {
            throw NSFileProviderError(.syncAnchorExpired)
        }
        if container != .workingSet { _ = try frame.item(container) }
        if listing?.0 != token.start || listing?.1 != token.kind {
            let locale = Locale(identifier: "en_US_POSIX")
            let items = frame.byID.values.filter { visible($0, in: frame) }.sorted { a, b in
                if token.kind == .date && a.entry.mtime != b.entry.mtime { return a.entry.mtime > b.entry.mtime }
                let cmp = a.filename.compare(b.filename, options: [.caseInsensitive, .numeric],
                                             range: nil, locale: locale)
                if cmp == .orderedSame { return a.entry.path.utf8.lexicographicallyPrecedes(b.entry.path.utf8) }
                return cmp == .orderedAscending
            }
            listing = (token.start, token.kind, items)
        }
        let rows = listing!.2
        guard token.offset == 0 || token.offset < rows.count else { throw NSFileProviderError(.syncAnchorExpired) }
        let end = min(token.offset + limit, rows.count)
        let next = Cursor(kind: token.kind, owner: owner, start: token.start, end: nil, offset: end)
        if end == rows.count { listing = nil }
        return try (Array(rows[token.offset..<end]), end == rows.count ? nil : NSFileProviderPage(next.data()))
    }

    func enumerateItems(for observer: NSFileProviderEnumerationObserver, startingAt page: NSFileProviderPage) {
        do {
            let (items, next) = try self.page(page, limit: max(1, min(observer.suggestedPageSize ?? 200, 512)))
            if !items.isEmpty { observer.didEnumerate(items) }
            observer.finishEnumerating(upTo: next)
        } catch { observer.finishEnumeratingWithError(error) }
    }

    private func delta(_ old: AstraProviderSnapshot, _ new: AstraProviderSnapshot) -> [Change] {
        // Clean up replaced names first. Publish parent-before-child additions
        // and moves before deleting a former parent that contained a survivor.
        var later = Set<ID>()
        var updates: [AstraProviderItem] = []
        for (id, item) in new.byID where visible(item, in: new) {
            if let prior = old.byID[id], visible(prior, in: old) {
                if prior.itemVersion.contentVersion == item.itemVersion.contentVersion &&
                    prior.itemVersion.metadataVersion == item.itemVersion.metadataVersion { continue }
                var ancestor = prior.parentItemIdentifier
                while ancestor != .rootContainer, let parent = old.byID[ancestor], later.insert(ancestor).inserted {
                    ancestor = parent.parentItemIdentifier
                }
            }
            updates.append(item)
        }
        let removed = old.byID.values.filter { item in
            visible(item, in: old) && !(new.byID[item.itemIdentifier].map { visible($0, in: new) } ?? false)
        }.sorted { $1.entry.path.utf8.lexicographicallyPrecedes($0.entry.path.utf8) }
        updates.sort { $0.entry.path.utf8.lexicographicallyPrecedes($1.entry.path.utf8) }
        let before = removed.filter { !later.contains($0.itemIdentifier) }
        let after = removed.filter { later.contains($0.itemIdentifier) }
        return before.map { .remove($0.itemIdentifier) } + updates.map(Change.update)
            + after.map { .remove($0.itemIdentifier) }
    }

    private func batch(_ anchor: NSFileProviderSyncAnchor, limit: Int) throws -> ([Change], Cursor) {
        lock.lock()
        defer { lock.unlock() }
        guard !invalidated else { throw CocoaError(.userCancelled) }
        let token = try decode(anchor.rawValue)
        let frames = index.retained()
        guard token.kind == .changes, (token.end == nil) == (token.offset == 0),
              let from = frames.firstIndex(where: { $0.stamp == token.start }) else {
            throw NSFileProviderError(.syncAnchorExpired)
        }
        // Replaying the first unacknowledged batch must not silently pick a
        // later head. A created-and-deleted item could otherwise linger forever.
        if from == frames.count - 1 {
            guard token.end == nil else { throw NSFileProviderError(.syncAnchorExpired) }
            return ([], token)
        }
        let start = frames[from], end = frames[from + 1]
        guard token.end == nil || token.end == end.stamp else { throw NSFileProviderError(.syncAnchorExpired) }
        if changes?.0 != start.stamp || changes?.1 != end.stamp {
            changes = (start.stamp, end.stamp, delta(start, end))
        }
        let rows = changes!.2
        guard token.offset == 0 || token.offset < rows.count else { throw NSFileProviderError(.syncAnchorExpired) }
        let offset = min(token.offset + limit, rows.count)
        let next: Cursor
        if offset == rows.count {
            changes = nil
            next = Cursor(kind: .changes, owner: owner, start: end.stamp, end: nil, offset: 0)
        } else {
            next = Cursor(kind: .changes, owner: owner, start: start.stamp, end: end.stamp, offset: offset)
        }
        return (Array(rows[token.offset..<offset]), next)
    }

    func enumerateChanges(for observer: NSFileProviderChangeObserver, from anchor: NSFileProviderSyncAnchor) {
        do {
            let (rows, next) = try batch(anchor, limit: max(1, min(observer.suggestedBatchSize ?? 200, 512)))
            let bytes = try next.data()
            // Never invoke arbitrary callbacks under the lock.
            var removed: [ID] = []
            var updated: [NSFileProviderItem] = []
            for row in rows {
                switch row {
                case .remove(let id):
                    if !updated.isEmpty { observer.didUpdate(updated); updated.removeAll() }
                    removed.append(id)
                case .update(let item):
                    if !removed.isEmpty { observer.didDeleteItems(withIdentifiers: removed); removed.removeAll() }
                    updated.append(item)
                }
            }
            if !removed.isEmpty { observer.didDeleteItems(withIdentifiers: removed) }
            if !updated.isEmpty { observer.didUpdate(updated) }
            observer.finishEnumeratingChanges(upTo: NSFileProviderSyncAnchor(bytes),
                moreComing: next.end != nil || next.start != index.snapshot().stamp)
        } catch { observer.finishEnumeratingWithError(error) }
    }
}
