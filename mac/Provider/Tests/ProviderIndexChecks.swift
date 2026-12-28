import Foundation
import FileProvider
import UniformTypeIdentifiers

private typealias ID = NSFileProviderItemIdentifier
private typealias Page = NSFileProviderPage
private typealias Anchor = NSFileProviderSyncAnchor
private typealias Item = AstraProviderItem
private typealias Index = AstraProviderIndex
private typealias Enumerator = NSFileProviderEnumerator

private func pin(_ n: Int) -> String { String(format: "%064x", n) }
private func file(_ path: String, _ content: Int? = 1, _ time: Int64 = 0,
                  size: Int64 = 10) -> RemoteFile {
    RemoteFile(path: path, kind: "file", mtime: time, mode: 0o600,
               size: size, content_id: content.map(pin))
}
private func dir(_ path: String) -> RemoteFile {
    RemoteFile(path: path, kind: "dir", mtime: 0, mode: 0o700, size: nil)
}
private func link(_ path: String) -> RemoteFile {
    RemoteFile(path: path, kind: "link", mtime: 0, mode: 0o777, size: nil)
}
private func tree(_ n: Int, _ items: [RemoteFile]) -> FileTree { FileTree(commit: pin(n), entries: items) }
private func check(_ expression: @autoclosure () throws -> Bool, _ line: UInt = #line) throws {
    if try !expression() { throw AstraError("Provider check failed at line \(line)") }
}
private func rejects<T>(_ call: @autoclosure () throws -> T, _ line: UInt = #line) throws {
    do { _ = try call() } catch { return }
    throw AstraError("Expected rejection at line \(line)")
}
private final class Box<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: T
    init(_ initial: T) { value = initial }
    func change(_ operation: (inout T) -> Void) {
        lock.lock()
        defer { lock.unlock() }
        operation(&value)
    }
    func get() -> T {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}
private func anchor(_ e: Enumerator) throws -> Anchor {
    let box = Box<Anchor?>(nil)
    e.currentSyncAnchor? { token in box.change { $0 = token } }
    guard let result = box.get(), result.rawValue.count <= 500 else { throw AstraError("Missing sync anchor") }
    return result
}

private final class Listing: NSObject, NSFileProviderEnumerationObserver {
    var items: [Item] = []
    var finished = 0
    var next: Page?
    var error: NSError?
    let suggestedPageSize: Int
    init(_ e: Enumerator, _ start: Page? = nil, byDate: Bool = false, limit: Int = 2) {
        self.suggestedPageSize = limit
        super.init()
        let data = byDate ? Page.initialPageSortedByDate : Page.initialPageSortedByName
        e.enumerateItems(for: self, startingAt: start ?? Page(data as Data))
        precondition(finished == 1 && items.count <= max(1, limit))
        precondition((next?.rawValue.count ?? 0) <= 500)
    }
    func didEnumerate(_ updatedItems: [NSFileProviderItem]) {
        items += updatedItems.map { $0 as! Item }
    }
    func finishEnumerating(upTo nextPage: Page?) { finished += 1; next = nextPage }
    func finishEnumeratingWithError(_ error: Error) { finished += 1; self.error = error as NSError }
}

private final class Changes: NSObject, NSFileProviderChangeObserver {
    var deleted: [ID] = []
    var updated: [Item] = []
    var ordered: [ID] = []
    var finished = 0
    var next: Anchor?
    var more = false
    var error: NSError?
    let suggestedBatchSize: Int
    init(_ e: Enumerator, _ from: Anchor, limit: Int = 5) {
        suggestedBatchSize = limit
        super.init()
        e.enumerateChanges?(for: self, from: from)
        precondition(finished == 1 && ordered.count <= max(1, limit))
        precondition((next?.rawValue.count ?? 0) <= 500)
        precondition(!more || next != from)
    }
    func didUpdate(_ updatedItems: [NSFileProviderItem]) {
        updated += updatedItems.map { $0 as! Item }
        ordered += updatedItems.map(\.itemIdentifier)
    }
    func didDeleteItems(withIdentifiers ids: [ID]) { deleted += ids; ordered += ids }
    func finishEnumeratingChanges(upTo anchor: Anchor, moreComing: Bool) {
        finished += 1
        next = anchor
        more = moreComing
    }
    func finishEnumeratingWithError(_ error: Error) { finished += 1; self.error = error as NSError }
}

private func testItems() throws {
    let grant = Access(branch: "main", subtree: "Share", fork: false, max_upload: 100)
    let rows = [dir("Share"), dir("Share/Sub"), file("Share/Sub/clip.mp4"), file("Share/large", size: 200),
                file("ShareOther"), dir("Share/Links"), link("Share/Links/hidden"), file("Share/odd.app")]
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, rows), access: grant)
    let root = try idx.item(.rootContainer)
    let scoped = try idx.item(path: "Share")
    let folder = try idx.item(path: "Share/Sub")
    let clip = try idx.item(path: "Share/Sub/clip.mp4")
    let protocolItem: NSFileProviderItem = clip
    try check(!root.filename.isEmpty && root.contentType == .folder && root.parentItemIdentifier == .rootContainer)
    try check(root.capabilities == .allowsReading && scoped.capabilities == [.allowsReading, .allowsAddingSubItems])
    try check(folder.capabilities == [.allowsReading, .allowsAddingSubItems, .allowsRenaming,
                                      .allowsReparenting])
    try check(clip.capabilities.contains(.allowsWriting) && !clip.capabilities.contains(.allowsTrashing))
    try check(protocolItem.itemVersion?.contentVersion.count == 32 && protocolItem.contentType == .mpeg4Movie)
    try check(clip.parentItemIdentifier == folder.itemIdentifier && clip.filename == "clip.mp4")
    try check(clip.documentSize?.intValue == 10 && clip.itemVersion.metadataVersion.count <= 128)
    try check(!clip.itemIdentifier.rawValue.contains("clip"))
    try check(try idx.item(path: "ShareOther").capabilities == .allowsReading)
    try check(try !idx.item(path: "Share/large").capabilities.contains(.allowsWriting))
    try check(try !idx.item(path: "Share/Links").capabilities.contains(.allowsDeleting))
    try check(try idx.item(path: "Share/odd.app").contentType == .data)
    let watch = try idx.enumerator(for: .workingSet)
    let before = try anchor(watch)
    try idx.apply(tree(2, rows.filter { $0.path != clip.entry.path }), from: pin(1))
    try check(try idx.item(folder.itemIdentifier).capabilities.contains(.allowsDeleting))
    try check(Changes(watch, before).updated.first?.itemIdentifier == folder.itemIdentifier)
    try rejects(try idx.item(path: "Share/Links/hidden"))
    try rejects(try idx.item(path: "share"))
    try rejects(try idx.item(ID("missing")))
    try rejects(try idx.enumerator(for: .trashContainer))
    let frozen = try Index(scope: "D", ref: pin(1), tree: tree(1, rows),
                           access: Access(branch: "*", subtree: nil, fork: true, max_upload: 1_000))
    try check(try frozen.item(path: "Share/Sub").capabilities == .allowsReading)
    try rejects(try frozen.apply(tree(2, rows), from: pin(1)))
    try rejects(try Index(scope: "D", ref: "main", tree: tree(1, [dir("A"), file("a")])))
    try rejects(try Index(scope: "D", ref: "main", tree: tree(1, [dir("é"), file("e\u{301}/B")])))
    let decomp = Access(branch: "main", subtree: "e\u{301}", fork: false, max_upload: 1_000)
    let exact = try Index(scope: "D", ref: "main", tree: tree(2, [dir("é"), file("é/v")]), access: decomp)
    try check(try exact.item(path: "é/v").capabilities == .allowsReading)
    try rejects(try exact.item(path: "e\u{301}/v"))
    let oneFile = Access(branch: "main", subtree: "singleton", fork: false, max_upload: 100)
    let fileOnly = try Index(scope: "D", ref: "main", tree: tree(3, [file("singleton")]), access: oneFile)
    try check(try fileOnly.item(path: "singleton").capabilities == .allowsReading)
}

private func testMoves() throws {
    let original = [dir("A"), dir("A/Child"), file("A/Child/data"), file("A/a"), file("copy"), dir("B")]
    let target = [dir("B/Renamed"), dir("B/Renamed/Child"), file("B/Renamed/Child/data"),
                  file("B/Renamed/a"), file("copy"), dir("B")]
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, original))
    let start = idx.snapshot()
    let old = try start.item(path: "A")
    let child = try start.item(path: "A/Child/data")
    let b = try start.item(path: "B")
    let working = try idx.enumerator(for: .workingSet), workingStart = try anchor(working)
    let atRoot = try idx.enumerator(for: .rootContainer), rootStart = try anchor(atRoot)
    let inB = try idx.enumerator(for: b.itemIdentifier), bStart = try anchor(inB)
    let watch = try idx.enumerator(for: child.itemIdentifier), watchedStart = try anchor(watch)
    let updated = try idx.apply(tree(2, target), from: pin(1), renames: ["A": "B/Renamed"])
    let moved = try updated.item(path: "B/Renamed")
    let sameChild = try idx.item(child.itemIdentifier)
    try check(old.itemIdentifier == moved.itemIdentifier && moved.parentItemIdentifier == b.itemIdentifier)
    try check(old.itemVersion.metadataVersion != moved.itemVersion.metadataVersion)
    try check(sameChild.entry.path == "B/Renamed/Child/data" && sameChild.commit == pin(2))
    try check(sameChild.itemVersion.contentVersion == child.itemVersion.contentVersion)
    try check(sameChild.itemVersion.metadataVersion == child.itemVersion.metadataVersion)
    try check(try start.item(path: "A/Child/data").commit == pin(1))
    let all = Changes(working, workingStart)
    try check(all.ordered == [old.itemIdentifier] && all.deleted.isEmpty)
    try check(Changes(atRoot, rootStart).deleted == [old.itemIdentifier])
    try check(Changes(inB, bStart).updated.first?.itemIdentifier == old.itemIdentifier)
    let unchanged = Changes(watch, watchedStart)
    try check(unchanged.ordered.isEmpty)
    try rejects(try idx.apply(tree(3, original), from: pin(1)))
    try rejects(try idx.apply(tree(3, original), from: pin(2), renames: ["B": "A", "B/Renamed": "A/Child"]))
    try rejects(try idx.apply(tree(2, original), from: pin(2)))
    try check(idx.snapshot().tree.commit == pin(2))
    let removed = try idx.apply(tree(3, [file("copy"), file("other")]), from: pin(2))
    let drops = Changes(working, all.next!, limit: 10)
    try check(drops.updated.map(\.filename) == ["other"])
    try check(drops.deleted.firstIndex(of: child.itemIdentifier)! < drops.deleted.firstIndex(of: moved.itemIdentifier)!)
    try check(Changes(watch, unchanged.next!).deleted == [child.itemIdentifier])
    try check(try removed.item(path: "other").itemIdentifier != start.item(path: "copy").itemIdentifier)
    try rejects(try idx.item(child.itemIdentifier))
    let reborn = try idx.apply(tree(4, original), from: pin(3))
    try check(try reborn.item(path: "A/Child/data").itemIdentifier != child.itemIdentifier)
    let replacement = try idx.apply(tree(5, [file("A")]), from: pin(4))
    try check(try reborn.item(path: "A").itemIdentifier != replacement.item(path: "A").itemIdentifier)
}

private func testPages() throws {
    let rows = [file("A10", 5, 10), file("A2", 2, 30), dir("A"), file("A/nested"), file("z", 3, 20)]
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, rows))
    let root = try idx.enumerator(for: .rootContainer)
    let base = try anchor(root)
    // Advance before first page and again before continuation.
    try idx.apply(tree(2, [file("B")]), from: pin(1))
    let first = Listing(root)
    try check(first.items.map(\.filename) == ["A", "A2"] && first.next != nil)
    try idx.apply(tree(3, [file("B"), file("C")]), from: pin(2))
    let bytes = try idx.archive()
    let restored = try Index(scope: "D", ref: "main", archive: bytes)
    let resumed = try restored.enumerator(for: .rootContainer)
    let tail = Listing(resumed, first.next)
    try check(tail.items.map(\.filename) == ["A10", "z"] && tail.next == nil)
    try check(tail.items.allSatisfy { $0.commit == pin(1) })
    let working = try restored.enumerator(for: .workingSet)
    try check(Listing(working, first.next).error?.code == NSFileProviderError.syncAnchorExpired.rawValue)
    try check(Changes(working, base).error?.code == NSFileProviderError.syncAnchorExpired.rawValue)
    try check(Changes(resumed, Anchor(first.next!.rawValue)).error != nil)
    try check(Listing(resumed, Page(base.rawValue)).error != nil)
    try check(Listing(resumed, Page(Data(repeating: 0, count: 501))).error != nil)
    try check(Changes(resumed, Anchor(Data())).error != nil)
    var corrupt = first.next!.rawValue
    corrupt[0] ^= 1
    try check(Listing(resumed, Page(corrupt)).error?.code == NSFileProviderError.syncAnchorExpired.rawValue)
    try rejects(try Index(scope: "X", ref: "main", archive: bytes))
    try rejects(try Index(scope: "D", ref: "dev", archive: bytes))
    try rejects(try Index(scope: "D", ref: "main", archive: Data(bytes.dropLast())))
    let scoped = try Index(scope: "D", ref: "main", archive: bytes,
                           access: Access(branch: "*", subtree: nil, fork: false, max_upload: 100))
    try check(try scoped.item(path: "B").itemIdentifier == restored.item(path: "B").itemIdentifier)
    try check(try Changes(scoped.enumerator(for: .rootContainer), base).error != nil)
    let fresh = try Index(scope: "D", ref: "main", tree: tree(1, rows))
    let dated = Listing(try fresh.enumerator(for: .rootContainer), byDate: true)
    try check(dated.items.map(\.filename) == ["A2", "z"])
    try check(try Listing(fresh.enumerator(for: .workingSet), limit: 10).items.count == 5)
    root.invalidate()
    try check(Listing(root).error?.code == CocoaError.userCancelled.rawValue)
    try check(Changes(root, base).error?.code == CocoaError.userCancelled.rawValue)
    try rejects(try anchor(root))
}

private func testDeltas() throws {
    let initial = [file("a"), file("delete"), file("legacy", nil), file("metadata")]
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, initial))
    let working = try idx.enumerator(for: .workingSet)
    let start = try anchor(working)
    let idle = Changes(working, start)
    try check(idle.next == start && !idle.more && idle.ordered.isEmpty)
    let old = idx.snapshot()
    let changed = [file("a", 2), file("legacy", nil), file("metadata", 1, 4), file("new")]
    try idx.apply(tree(2, changed), from: pin(1))
    let a = try idx.item(path: "a"), metadata = try idx.item(path: "metadata")
    try check(try old.item(path: "a").itemIdentifier == a.itemIdentifier)
    try check(try old.item(path: "a").itemVersion.contentVersion != a.itemVersion.contentVersion)
    let pinned = try idx.item(a.itemIdentifier, matching: old.item(path: "a").itemVersion)
    try check(pinned.commit == pin(1) && pinned.entry.content_id == pin(1))
    try check(try idx.item(a.itemIdentifier, matching: nil).commit == pin(2))
    try check(try old.item(path: "metadata").itemVersion.contentVersion == metadata.itemVersion.contentVersion)
    try check(try old.item(path: "metadata").itemVersion.metadataVersion != metadata.itemVersion.metadataVersion)
    let first = Changes(working, start, limit: 1)
    try check(try first.deleted == [old.item(path: "delete").itemIdentifier] && first.more)
    let second = Changes(working, first.next!, limit: 2)
    try check(second.updated.map(\.filename) == ["a", "legacy"] && second.more)
    try idx.apply(tree(3, changed + [file("latest")]), from: pin(2))
    let restarted = try Index(scope: "D", ref: "main", archive: idx.archive())
    let other = try restarted.enumerator(for: .workingSet)
    let replayed = Changes(other, first.next!, limit: 2)
    try check(replayed.ordered == second.ordered && replayed.next == second.next)
    let third = Changes(other, replayed.next!, limit: 3)
    try check(third.updated.map(\.filename) == ["metadata", "new"] && third.more)
    try check(third.updated.allSatisfy { $0.commit == pin(2) })
    let fourth = Changes(other, third.next!)
    try check(fourth.updated.map(\.filename) == ["latest", "legacy"] && !fourth.more)
    try check(try fourth.next == anchor(other))
    let expired = try Index(scope: "D", ref: "main", archive: idx.archive(), historyLimit: 2)
    let stale = Changes(try expired.enumerator(for: .workingSet), first.next!)
    try check(stale.error?.code == NSFileProviderError.syncAnchorExpired.rawValue)
    try rejects(try expired.item(a.itemIdentifier, matching: pinned.itemVersion))
}

private func testInterruptedFirstBatch() throws {
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, []))
    let working = try idx.enumerator(for: .workingSet)
    let initial = try anchor(working)
    try idx.apply(tree(2, [file("transient")]), from: pin(1))
    let interrupted = Changes(working, initial)
    try idx.apply(tree(3, []), from: pin(2))
    let recovery = try Index(scope: "D", ref: "main", archive: idx.archive())
    let resumed = try recovery.enumerator(for: .workingSet)
    let replay = Changes(resumed, initial)
    try check(replay.ordered == interrupted.ordered && replay.next == interrupted.next && replay.more)
    let last = Changes(resumed, replay.next!)
    try check(!last.more && last.deleted == replay.ordered && last.deleted.count == 1)
}

private func testRacingWriters() throws {
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, [file("a")]))
    let pinned = idx.snapshot()
    let winners = Box<[Int]>([])
    DispatchQueue.concurrentPerform(iterations: 12) { i in
        let n = i + 2
        if (try? idx.apply(tree(n, [file("a", n)]), from: pinned.tree.commit)) != nil {
            winners.change { $0.append(n) }
        }
    }
    let accepted = winners.get()
    try check(accepted.count == 1)
    let current = try idx.item(path: "a")
    try check(current.entry.content_id == pin(accepted[0]) && current.commit == pin(accepted[0]))
    try check(try pinned.item(path: "a").entry.content_id == pin(1))
}

private func testMoveFromDeletedParent() throws {
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, [dir("old"), file("old/item"), file("target")]))
    let old = idx.snapshot()
    let start = try idx.enumerator(for: .workingSet)
    let before = try anchor(start)
    try idx.apply(tree(2, [file("target")]), from: pin(1), renames: ["old/item": "target"])
    let moved = try idx.item(path: "target")
    try check(try moved.itemIdentifier == old.item(path: "old/item").itemIdentifier)
    let result = Changes(start, before)
    try check(try result.ordered == [
        old.item(path: "target").itemIdentifier, moved.itemIdentifier, old.item(path: "old").itemIdentifier
    ])
}

private func testScale() throws {
    let count = 2_101
    let idx = try Index(scope: "D", ref: "main", tree: tree(1, []))
    let working = try idx.enumerator(for: .workingSet)
    let base = try anchor(working)
    let entries = (0..<count).map { file("frame-\($0).png", $0) }
    try idx.apply(tree(2, entries), from: pin(1))
    var cursor = base
    var changes = Set<ID>()
    while true {
        let result = Changes(working, cursor, limit: 37)
        try check(result.error == nil && result.next != cursor)
        cursor = result.next!
        for id in result.ordered { try check(changes.insert(id).inserted) }
        if !result.more { break }
    }
    let root = try idx.enumerator(for: .rootContainer)
    var page: Page?, paths = [String]()
    repeat {
        let result = Listing(root, page, limit: 47)
        try check(result.error == nil && result.next != page)
        page = result.next
        paths += result.items.map { $0.entry.path }
    } while page != nil
    try check(changes.count == count && paths == entries.map(\.path))
}

@main struct Checks {
    static func main() {
        do { try run() } catch {
            print("FAIL \(error)")
            exit(1)
        }
    }

    static func run() throws {
        try testItems()
        try testMoves()
        try testPages()
        try testDeltas()
        try testInterruptedFirstBatch()
        try testRacingWriters()
        try testMoveFromDeletedParent()
        try testScale()
        print("PASS Provider index, scoped permissions, immutable versions, moves, deletes, paging, restart, anchor replay and 2101 items")
    }
}
