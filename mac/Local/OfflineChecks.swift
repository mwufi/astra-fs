// Isolated app entry point. Uses the real Workspace, pipe protocol and packaged helper.
import Foundation
import Darwin

@main
struct OfflineChecks {
    @MainActor
    static func ready(_ workspace: Workspace) async throws -> OfflineCopy {
        let deadline = ContinuousClock.now + .seconds(20)
        while ContinuousClock.now < deadline {
            if let error = workspace.error { throw AstraError(error) }
            if let copy = workspace.offline {
                if copy.status.paused { throw AstraError(copy.status.reason) }
                if copy.status.phase == .ready { return copy }
            }
            try await Task.sleep(for: .milliseconds(50))
        }
        throw AstraError("Offline check timed out.")
    }

    @MainActor
    static func run(_ workspace: Workspace) async throws {
        let args = CommandLine.arguments
        func physical(_ path: String) -> String? {
            guard let resolved = realpath(path, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
        guard args.count == 3, args[1].hasPrefix("http://127.0.0.1:"),
              physical(NSHomeDirectory()) == args[2],
              physical(FileManager.default.currentDirectoryPath + "/mac") == args[2],
              args[2].hasPrefix("/private/") else { throw AstraError("Expected an isolated test home.") }
        workspace.address = args[1]
        workspace.token = try Credentials.read(URL(fileURLWithPath: "tokens/worker.token"))
        workspace.branch = "shots"
        await workspace.connect()
        guard let tree = workspace.tree, !workspace.canSyncFolder else {
            throw AstraError("Unexpected workspace grant.")
        }
        workspace.navigate("work")
        let selection = OfflineSelection(branch: "shots", subtree: "work", commit: tree.commit, fileLimit: 32 << 20)
        let estimate = selection.estimate(tree)
        guard workspace.canSyncFolder, estimate == (4, 1, 1) else {
            throw AstraError("Incorrect size estimate.")
        }
        await workspace.startOffline(selection)
        let first = try await ready(workspace)
        let directory = first.status.directory
        let note = directory.appendingPathComponent("note.txt")
        let bookmark = try directory.bookmarkData()
        guard first.status.skipped == 1, workspace.mounted == nil,
              try Data(contentsOf: note) == Data("base".utf8), await workspace.pauseOffline(),
              workspace.offline == nil else {
            throw AstraError("Initial offline sync was incomplete.")
        }
        try Data("offline".utf8).write(to: note, options: .atomic)
        await workspace.startOffline(selection)
        let second = try await ready(workspace)
        var stale = false
        let resolved = try URL(resolvingBookmarkData: bookmark, options: [.withoutMounting, .withoutUI],
                               relativeTo: nil, bookmarkDataIsStale: &stale)
        guard second.status.commit != first.status.commit, second.status.conflicts == 0, !stale,
              physical(resolved.path) == physical(directory.path), second.status.directory == directory else {
            throw AstraError("Offline edit or bookmark was lost.")
        }
        await workspace.changeBranch("main")
        guard workspace.offline == nil, workspace.branch == "main", !workspace.canSyncFolder,
              try Data(contentsOf: note) == Data("offline".utf8), await workspace.disconnect() else {
            throw AstraError("Branch switch did not leave a private working copy.")
        }
        print(#"{"resumed":true}"#)
    }

    @MainActor
    static func main() async {
        let workspace = Workspace()
        do { try await run(workspace) }
        catch {
            await workspace.disconnect()
            FileHandle.standardError.write(Data("Offline check failed. \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
