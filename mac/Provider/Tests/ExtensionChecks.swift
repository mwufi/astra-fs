import FileProvider
import Foundation
import UniformTypeIdentifiers

private typealias ID = NSFileProviderItemIdentifier
private typealias Anchor = NSFileProviderSyncAnchor
private typealias Item = AstraProviderItem
private typealias App = AstraLocationsExtension

private func check(_ condition: Bool, _ line: UInt = #line) throws {
    guard condition else { throw AstraError("Extension check failed at line \(line).") }
}

private func expect<T>(_ block: () async throws -> T, code: Int? = nil, _ line: UInt = #line) async throws {
    do { _ = try await block() }
    catch {
        if let code { try check((error as NSError).code == code, line) }
        return
    }
    throw AstraError("Missing rejection at line \(line).")
}

private final class MemoryVault: AstraVault, @unchecked Sendable {
    private let lock = NSLock()
    private var entries: [String: Data] = [:]
    private var signals = 0
    func save(_ account: AstraAccount) throws {
        try lock.withLock { entries[account.id] = try JSONEncoder().encode(account) }
    }
    func load(_ id: String) throws -> AstraAccount {
        guard let value = lock.withLock({ entries[id] }) else { throw NSFileProviderError(.notAuthenticated) }
        return try JSONDecoder().decode(AstraAccount.self, from: value)
    }
    func forget(_ id: String) { _ = lock.withLock { entries.removeValue(forKey: id) } }
    func notify() { lock.withLock { signals += 1 } }
    var count: Int { lock.withLock { signals } }
}

private final class Template: NSObject, NSFileProviderItem {
    let itemIdentifier: ID
    let parentItemIdentifier: ID
    let filename: String
    let contentType: UTType
    init(_ name: String, _ parent: ID, _ type: UTType, _ id: ID = ID(UUID().uuidString)) {
        itemIdentifier = id
        parentItemIdentifier = parent
        filename = name
        contentType = type
        super.init()
    }
}

private final class Listing: NSObject, NSFileProviderEnumerationObserver {
    var items: [Item] = []
    var finished = false
    var error: Error?
    func didEnumerate(_ batch: [NSFileProviderItem]) { items += batch.compactMap { $0 as? Item } }
    func finishEnumerating(upTo page: NSFileProviderPage?) { finished = page == nil }
    func finishEnumeratingWithError(_ error: Error) { self.error = error }
}

private final class Changes: NSObject, NSFileProviderChangeObserver {
    private let reply: CheckedContinuation<[Item], Error>
    private var items = [Item]()
    init(_ reply: CheckedContinuation<[Item], Error>) { self.reply = reply }
    func didUpdate(_ batch: [NSFileProviderItem]) { items += batch.compactMap { $0 as? Item } }
    func didDeleteItems(withIdentifiers ids: [ID]) {}
    func finishEnumeratingChanges(upTo anchor: Anchor, moreComing: Bool) {
        if moreComing { reply.resume(throwing: AstraError("Unexpected extra change page.")) }
        else { reply.resume(returning: items) }
    }
    func finishEnumeratingWithError(_ error: Error) { reply.resume(throwing: error) }
}

private func lookup(_ app: App, _ id: ID) async throws -> Item {
    try await withCheckedThrowingContinuation { reply in
        _ = app.item(for: id, request: .init()) { item, error in
            if let item = item as? Item { reply.resume(returning: item) }
            else { reply.resume(throwing: error ?? AstraError("Lookup lost item.")) }
        }
    }
}

private func listing(_ app: App, _ id: ID) throws -> [Item] {
    let cursor = try app.enumerator(for: id, request: .init())
    defer { cursor.invalidate() }
    let page = Listing()
    cursor.enumerateItems(for: page, startingAt: .init(NSFileProviderPage.initialPageSortedByName as Data))
    if let error = page.error { throw error }
    try check(page.finished)
    return page.items
}

private func add(_ app: App, _ template: Template, _ file: URL?) async throws -> Item {
    try await withCheckedThrowingContinuation { reply in
        _ = app.createItem(basedOn: template, fields: [.filename, .parentItemIdentifier, .contents],
                           contents: file, options: [], request: .init()) { item, pending, fetch, error in
            if let item = item as? Item, pending.isEmpty, !fetch, error == nil { reply.resume(returning: item) }
            else { reply.resume(throwing: error ?? AstraError("Unconfirmed creation.")) }
        }
    }
}

private func edit(_ app: App, _ old: Item, _ name: String, _ file: URL?) async throws -> Item {
    let template = Template(name, old.parentItemIdentifier, old.contentType, old.itemIdentifier)
    var fields: NSFileProviderItemFields = []
    if file != nil { fields.insert(.contents) }
    if name != old.filename { fields.insert(.filename) }
    return try await withCheckedThrowingContinuation { reply in
        _ = app.modifyItem(template, baseVersion: old.itemVersion, changedFields: fields,
                           contents: file, options: [], request: .init()) { item, pending, fetch, error in
            if let item = item as? Item, pending.isEmpty, !fetch, error == nil { reply.resume(returning: item) }
            else { reply.resume(throwing: error ?? AstraError("Unconfirmed change.")) }
        }
    }
}

private func delete(_ app: App, _ item: Item) async throws {
    try await withCheckedThrowingContinuation { (reply: CheckedContinuation<Void, Error>) in
        _ = app.deleteItem(identifier: item.itemIdentifier, baseVersion: item.itemVersion,
                           options: [], request: .init()) { error in
            if let error { reply.resume(throwing: error) }
            else { reply.resume() }
        }
    }
}

private func fetch(_ app: App, _ item: Item, _ span: NSRange? = nil) async throws -> Data {
    try await withCheckedThrowingContinuation { reply in
        let got: AstraFetchHandler.Reply = { url, result, range, flags, error in
            do {
                if let error { throw error }
                guard let url, let version = (result as? Item)?.itemVersion else { throw AstraError("No handoff.") }
                defer { try? FileManager.default.removeItem(at: url) }
                try check(version.contentVersion == item.itemVersion.contentVersion && flags.isEmpty)
                let file = try FileHandle(forReadingFrom: url)
                defer { try? file.close() }
                try file.seek(toOffset: UInt64(range.location))
                reply.resume(returning: try file.readToEnd() ?? Data())
            } catch { reply.resume(throwing: error) }
        }
        if let span {
            _ = app.fetchPartialContents(for: item.itemIdentifier, version: item.itemVersion,
                                         request: .init(), minimalRange: span, aligningTo: 4096, options: [],
                                         completionHandler: got)
        } else {
            _ = app.fetchContents(for: item.itemIdentifier, version: item.itemVersion, request: .init()) {
                got($0, $1, NSRange(), [], $2)
            }
        }
    }
}

private func exercise(_ app: App, _ store: AstraDomainStore, _ id: String, _ temp: URL,
                      _ supervisor: WorkspaceAPI) async throws -> ID {
    let root = try await lookup(app, .rootContainer)
    try check(root.entry.isFolder && !root.capabilities.contains(.allowsAddingSubItems))
    let listing = try listing(app, .rootContainer)
    guard let work = listing.first(where: { $0.filename == "work" }) else { throw AstraError("No workspace.") }
    try await expect({ try store.forget(id) })
    let blocked = App(store: store, id: id, temporary: temp, changed: {})
    try await expect({ try await lookup(blocked, .rootContainer) })
    let a = Template("demo + 渚.blend", work.itemIdentifier, .data)
    let file = temp.appendingPathComponent("input")
    let data = Data(repeating: 0xa5, count: (2 << 20) + 1)
    try data.write(to: file)
    try await expect({ try await add(app, Template("link", work.itemIdentifier, .symbolicLink), file) })
    try await expect({ try await add(app, Template("bad", work.itemIdentifier, .data), nil) })
    let asset = try await add(app, a, file)
    try check(asset.itemIdentifier != a.itemIdentifier && asset.filename == a.filename && asset.entry.size == Int64(data.count))
    try await expect({ try await add(app, a, file) }, code: NSFileProviderError.Code.filenameCollision.rawValue)
    let part = NSRange(location: data.count - 3, length: 3)
    try check(try await fetch(app, asset, part) == data.suffix(4097))
    let saved = Data("edited".utf8)
    try saved.write(to: file)
    let updated = try await edit(app, asset, "different name.usd", file)
    try check(updated.itemIdentifier == asset.itemIdentifier)
    try check(try await fetch(app, updated) == saved)
    try check(try await fetch(app, asset, part) == data.suffix(4097))
    let moved = try await edit(app, updated, "A real file.blend", nil)
    try check(moved.itemIdentifier == asset.itemIdentifier && moved.filename == "A real file.blend")

    let watcher = try app.enumerator(for: .workingSet, request: .init())
    defer { watcher.invalidate() }
    let anchor: Anchor? = await withCheckedContinuation { reply in
        watcher.currentSyncAnchor? { reply.resume(returning: $0) }
    }
    guard let anchor else { throw AstraError("No anchor.") }
    let next = Data("from peer".utf8)
    try next.write(to: file, options: .atomic)
    let peer = try await supervisor.upload(file, remote: moved.entry.path, branch: "shots",
                                           base: moved.commit, limit: 1024) { _, _, _ in }
    let seen: [Item] = try await withCheckedThrowingContinuation { reply in
        watcher.enumerateChanges?(for: Changes(reply), from: anchor)
    }
    try check(seen.contains { $0.commit == peer && $0.itemIdentifier == moved.itemIdentifier })
    let latest = try await lookup(app, moved.itemIdentifier)
    try check(try await fetch(app, latest) == next)
    try await expect({ try await edit(app, moved, "stale.blend", nil) })
    try await expect({ try await delete(app, moved) }, code: NSFileProviderError.Code.deletionRejected.rawValue)
    try check(try await supervisor.head("shots") == peer)
    let folder = try await add(app, Template("Temporary", work.itemIdentifier, .folder), nil)
    try await delete(app, folder)
    try await delete(app, folder)
    try await expect({ try await lookup(app, folder.itemIdentifier) }, code: NSFileProviderError.Code.noSuchItem.rawValue)
    app.invalidate()
    try await expect({ try await lookup(app, .rootContainer) }, code: CocoaError.Code.userCancelled.rawValue)
    return moved.itemIdentifier
}

private func run() async throws {
    let args = CommandLine.arguments
    guard args.count == 2, args[1].hasPrefix("http://127.0.0.1:"),
          FileManager.default.currentDirectoryPath == ProcessInfo.processInfo.environment["HOME"] else {
        throw AstraError("Use an isolated fixture.")
    }
    func origin(_ name: String) throws -> SessionOrigin {
        let token = try String(contentsOf: URL(fileURLWithPath: "tokens/\(name).token"), encoding: .utf8)
        return try SessionOrigin(address: args[1], token: token)
    }
    let temp = URL(fileURLWithPath: "provider", isDirectory: true)
    try FileManager.default.createDirectory(at: temp, withIntermediateDirectories: false)
    let vault = MemoryVault()
    let store = AstraDomainStore(group: temp, vault: vault)
    let worker = try origin("worker")
    let supervisor = try WorkspaceAPI(origin: origin("agent"))
    try await expect({ try store.open("../provider") })
    let account = try await store.prepare(worker, branch: "shots")
    let id = account.id
    try await expect({ try account.checked(for: UUID().uuidString) })
    let itemID = try await exercise(App(store: store, id: id, temporary: temp, changed: { vault.notify() }),
                                    store, id, temp, supervisor)
    let raw = try Data(contentsOf: store.state(id))
    let saved = String(decoding: raw, as: UTF8.self)
    try check(!saved.contains(worker.token) && !saved.contains(args[1]) && vault.count == 6)
    let stale = temp.appendingPathComponent("astra-" + id + "/astra-fetch-" + UUID().uuidString)
    try Data().write(to: stale)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stale.path)
    do {
        let app = App(store: store, id: id, temporary: temp, changed: {})
        let restored = try await lookup(app, itemID)
        try check(!FileManager.default.fileExists(atPath: stale.path))
        try check(restored.filename == "A real file.blend" && restored.entry.size == 9)
        try check(try await fetch(app, restored) == Data("from peer".utf8))
        app.invalidate()
    }
    try await store.afterRemoval(id)
    try await expect({ try vault.load(id) })
    print("Verified File Provider callbacks, sparse and full reads, peer updates, restart and credential isolation.")
}

@main
struct ExtensionChecks {
    static func main() async {
        do { try await run() }
        catch { FileHandle.standardError.write(Data("Check failed. \(error.localizedDescription)\n".utf8)); exit(1) }
    }
}
