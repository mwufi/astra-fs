import FileProvider
import Foundation

private func check(_ value: Bool, _ line: UInt = #line) throws {
    if !value { throw AstraError("Provider integration failed at line \(line).") }
}

private func reject<T>(_ operation: () async throws -> T, _ code: Int? = nil,
                       _ line: UInt = #line) async throws {
    do { _ = try await operation() }
    catch {
        if let code { try check((error as NSError).code == code, line) }
        return
    }
    throw AstraError("Unexpected success at line \(line).")
}

private func file(_ name: String, _ bytes: String) throws -> URL {
    let url = URL(fileURLWithPath: name)
    try Data(bytes.utf8).write(to: url, options: .withoutOverwriting)
    return url
}

@main
struct WriterChecks {
    static func run() async throws {
        let args = CommandLine.arguments
        guard args.count == 2, args[1].hasPrefix("http://127.0.0.1:"),
              FileManager.default.currentDirectoryPath == ProcessInfo.processInfo.environment["HOME"] else {
            throw AstraError("Use a disposable gateway and an isolated home.")
        }
        func client(_ name: String) throws -> WorkspaceAPI {
            let token = try String(contentsOf: URL(fileURLWithPath: "tokens/\(name).token"), encoding: .utf8)
            return try WorkspaceAPI(origin: SessionOrigin(address: args[1], token: token))
        }
        let api = try client("worker")
        let supervisor = try client("agent")
        let policy = try await api.access()
        let tree = try await api.tree("shots")
        try check(try await api.head("shots") == tree.commit)
        let index = try AstraProviderIndex(scope: "fixture", ref: "shots", tree: tree, access: policy)
        let checkpoint = URL(fileURLWithPath: "state.json")
        let writer = AstraProviderWriter(api: api, branch: "shots", index: index,
                                         persist: { try $0.write(to: checkpoint, options: .atomic) }, notify: {})
        let work = try index.item(path: "work")
        let root = NSFileProviderItemIdentifier.rootContainer
        let payload = try file("payload", "one")
        func folder(_ name: String, _ parent: NSFileProviderItemIdentifier) -> AstraProviderEdit {
            AstraProviderEdit(parent: parent, name: name, directory: true, contents: nil, fields: [.filename, .parentItemIdentifier])
        }
        func create(_ name: String, _ parent: NSFileProviderItemIdentifier, _ contents: URL) -> AstraProviderEdit {
            AstraProviderEdit(parent: parent, name: name, directory: false, contents: contents, fields: [.contents, .filename])
        }
        let progress = Progress(totalUnitCount: 1)
        try await reject({ try await writer.create(folder("outside", root), progress: progress) })
        try await reject({ try await writer.create(folder("../outside", work.itemIdentifier), progress: progress) })
        try await reject({ try await writer.remove(work.itemIdentifier, version: .init(work.itemVersion)) })
        try check(try await api.head("shots") == tree.commit)

        let cuts = try await writer.create(folder("Cuts", work.itemIdentifier), progress: progress).item
        let input = create("draft + %.txt", cuts.itemIdentifier, payload)
        let shot = try await writer.create(input, progress: progress).item
        try check(shot.entry.size == 3 && shot.entry.path == "work/Cuts/draft + %.txt")
        try await reject({ try await writer.create(input, progress: progress) },
                         NSFileProviderError.Code.filenameCollision.rawValue)
        try await reject({ try await writer.create(create("DRAFT + %.txt", cuts.itemIdentifier, payload), progress: progress) },
                         NSFileProviderError.Code.filenameCollision.rawValue)
        let now = try index.item(cuts.itemIdentifier)
        try await reject({ try await writer.remove(now.itemIdentifier, version: .init(now.itemVersion)) },
                         NSFileProviderError.Code.directoryNotEmpty.rawValue)
        let edit = AstraProviderEdit(parent: work.itemIdentifier, name: "new.txt", directory: false,
                                     contents: try file("update", "next"),
                                     fields: [.contents, .filename, .parentItemIdentifier, .tagData])
        let moved = try await writer.modify(shot.itemIdentifier, version: .init(shot.itemVersion),
                                            edit: edit, progress: progress)
        try check(moved.item.entry.size == 4)
        let history = try await api.history(moved.item.commit)
        try check(history.count >= 2 && history[1].id == shot.commit)
        try check((try? index.item(path: shot.entry.path)) == nil)
        let savedBytes = try await api.read(moved.item.entry, commit: moved.item.commit, range: 0..<4)
        try check(savedBytes == Data("next".utf8))
        try check(moved.item.itemIdentifier == shot.itemIdentifier && moved.item.entry.path == "work/new.txt")
        try check(moved.pending == [.tagData])
        let empty = try index.item(cuts.itemIdentifier)
        try await writer.remove(empty.itemIdentifier, version: .init(empty.itemVersion))
        let previous = try await api.head("shots")
        let peer = try await supervisor.upload(try file("peer", "fresh"), remote: "work/new.txt",
                                               branch: "shots", base: previous, limit: 1024) { _, _, _ in }
        try await reject({ try await writer.modify(shot.itemIdentifier, version: .init(moved.item.itemVersion),
                                                   edit: edit, progress: progress) },
                         NSFileProviderError.Code.cannotSynchronize.rawValue)
        try await reject({ try await writer.remove(shot.itemIdentifier, version: .init(moved.item.itemVersion)) },
                         NSFileProviderError.Code.deletionRejected.rawValue)
        try check(try await api.head("shots") == peer)
        let latest = try index.item(shot.itemIdentifier)
        let result = try await api.read(latest.entry, commit: latest.commit, range: 0..<5)
        try check(result == Data("fresh".utf8))

        // Actor serialization includes network suspension. Neither request
        // can use the other's parent or return a stale branch head.
        let a = folder("A", work.itemIdentifier)
        let b = folder("B", work.itemIdentifier)
        async let first = writer.create(a, progress: Progress(totalUnitCount: 1))
        async let second = writer.create(b, progress: Progress(totalUnitCount: 1))
        _ = try await (first, second)
        try await writer.refresh()
        let saved = try Data(contentsOf: checkpoint)
        let restored = try AstraProviderIndex(scope: "fixture", ref: "shots", archive: saved, access: policy)
        try check(try restored.item(path: "work/new.txt").itemIdentifier == shot.itemIdentifier)
        try check(try restored.item(path: "work/A").entry.isFolder && restored.item(path: "work/B").entry.isFolder)
        try check(try await api.head("shots") == restored.snapshot().tree.commit)
        try check(!String(decoding: saved, as: UTF8.self).contains("astra_v1_"))
        let readOnly = try client("viewer")
        let reader = AstraProviderWriter(api: readOnly, branch: "shots", index: index, persist: { _ in }, notify: {})
        try await reject({ try await reader.create(folder("C", work.itemIdentifier), progress: progress) })
        print("Verified scoped creates, collisions, atomic saves, moves, deletion, stale versions, concurrent publication and restart.")
    }

    static func main() async {
        do { try await run() }
        catch {
            FileHandle.standardError.write(Data("Provider check failed. \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
