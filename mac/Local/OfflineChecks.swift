// Isolated app entry point. Uses the real Workspace, pipe protocol and packaged helper.
import Foundation
import Combine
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

    // The branch can advance even when an open file prevents local removal.
    @MainActor
    private static func checkBusyRefresh(_ workspace: Workspace, directory: URL) async throws -> String {
        func wait(_ condition: () -> Bool) async throws {
            let deadline = ContinuousClock.now + .seconds(12)
            while !condition() {
                guard ContinuousClock.now < deadline, workspace.offline?.status.paused == false else {
                    throw AstraError("Browser failed to follow the working folder revision.")
                }
                try await Task.sleep(for: .milliseconds(25))
            }
        }
        let file = directory.appendingPathComponent("open.txt")
        try Data("held".utf8).write(to: file, options: .atomic)
        try await wait {
            workspace.offline?.status.phase == .ready && workspace.tree?.commit == workspace.offline?.status.commit &&
                workspace.entries.contains(where: { $0.path == "work/open.txt" })
        }
        guard let api = workspace.api, let base = workspace.tree?.commit else { throw AstraError("Missing peer.") }
        let reader = try FileHandle(forReadingFrom: file)
        defer { try? reader.close() }
        var refreshes = 0
        let observer = workspace.$tree.dropFirst().sink { _ in refreshes += 1 }
        defer { observer.cancel() }
        let next = try await api.apply(.remove("work/open.txt"), branch: "shots", base: base)
        try await wait { workspace.offline?.status.busyCount == 1 && workspace.tree?.commit == next }
        guard workspace.offline?.status.phase == .retrying, workspace.offline?.status.commit == next,
              !workspace.entries.contains(where: { $0.path == "work/open.txt" }),
              try reader.readToEnd() == Data("held".utf8), FileManager.default.fileExists(atPath: file.path) else {
            throw AstraError("Browser refresh lost the open-file wait.")
        }
        try reader.close()
        let settled = try await ready(workspace)
        guard settled.status.commit == next, settled.status.busyCount == nil, refreshes == 1,
              !FileManager.default.fileExists(atPath: file.path) else {
            throw AstraError("Finishing the deferred deletion refreshed the same revision again.")
        }
        return next
    }

    // A small save can commit before a later render fails in the same pass.
    // The browser must follow that revision while the render is still local.
    @MainActor
    private static func checkPartialRefresh(_ workspace: Workspace, directory: URL,
                                            key: String, base: String) async throws -> String {
        let current = ContinuousClock.now + .seconds(10)
        while workspace.tree?.commit != base && ContinuousClock.now < current {
            try await Task.sleep(for: .milliseconds(25))
        }
        guard workspace.tree?.commit == base, await workspace.pauseOffline(), workspace.offline == nil else {
            throw AstraError("Could not prepare the partial upload check.")
        }
        let progress = directory.appendingPathComponent("partial-progress.txt")
        let render = directory.appendingPathComponent("partial-render.mov")
        try Data("saved".utf8).write(to: progress, options: .atomic)
        guard FileManager.default.createFile(atPath: render.path, contents: nil) else {
            throw AstraError("Could not create the synthetic render.")
        }
        let writer = try FileHandle(forWritingTo: render)
        try writer.seek(toOffset: (33 << 20) - 4)
        try writer.write(contentsOf: Data("tail".utf8))
        try writer.synchronize()
        try writer.close()
        let choice = OfflineSelection(branch: "shots", subtree: "work", commit: base, fileLimit: 32 << 20)
        await workspace.startOffline(choice, resume: true, resumeKey: key)
        let deadline = ContinuousClock.now + .seconds(15)
        var partial: String?
        while ContinuousClock.now < deadline {
            if let error = workspace.error { throw AstraError(error) }
            if let state = workspace.offline?.status, state.phase == .retrying, state.commit != base {
                partial = state.commit
                break
            }
            try await Task.sleep(for: .milliseconds(25))
        }
        guard let partial else { throw AstraError("Render retry did not report the small edit.") }
        let refreshed = ContinuousClock.now + .seconds(10)
        while workspace.tree?.commit != partial && ContinuousClock.now < refreshed {
            try await Task.sleep(for: .milliseconds(25))
        }
        guard workspace.tree?.commit == partial,
              workspace.entries.contains(where: { $0.path == "work/partial-progress.txt" }),
              !workspace.entries.contains(where: { $0.path == "work/partial-render.mov" }),
              FileManager.default.fileExists(atPath: render.path) else {
            throw AstraError("Browser waited for the render instead of following the committed small edit.")
        }
        try FileManager.default.removeItem(at: render)
        let settled = try await ready(workspace)
        guard settled.status.commit == partial else {
            throw AstraError("Removing the unpublished render changed the branch.")
        }
        return partial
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
        // Applying settings from another location must keep the original branch and subtree.
        workspace.navigate()
        workspace.sheet = .offline
        await workspace.reviewWorkingFolder(first, .settings(limit: first.selection.fileLimit, resume: true))
        let managed = try await ready(workspace)
        guard managed.status.key == first.status.key, managed.selection.subtree == "work",
              SavedWorkingFolder.read(args[1])?.key == managed.status.key, !workspace.resumePending else {
            throw AstraError("Applying settings lost the bound folder.")
        }
        guard first.status.skipped == 1, workspace.mounted == nil,
              try Data(contentsOf: note) == Data("base".utf8), await workspace.pauseOffline(),
              workspace.offline == nil, workspace.sheet == nil else {
            throw AstraError("Initial offline sync was incomplete.")
        }
        try Data("offline".utf8).write(to: note, options: .atomic)
        await workspace.startOffline(selection, resume: true)
        let second = try await ready(workspace)
        var stale = false
        let resolved = try URL(resolvingBookmarkData: bookmark, options: [.withoutMounting, .withoutUI],
                               relativeTo: nil, bookmarkDataIsStale: &stale)
        guard second.status.commit != first.status.commit, second.status.conflicts == 0, !stale,
              physical(resolved.path) == physical(directory.path), second.status.directory == directory else {
            throw AstraError("Offline edit or bookmark was lost.")
        }
        // A new revision must arrive through the actual packaged helper.
        // Several rapid writes are intentionally allowed to coalesce.
        let nested = directory.appendingPathComponent("editor", isDirectory: true)
        try FileManager.default.createDirectory(at: nested, withIntermediateDirectories: false)
        let edit = nested.appendingPathComponent("sequence.txt")
        var samples: [Int] = []
        var pin = second.status.commit
        for wave in 1...5 {
            let started = DispatchTime.now().uptimeNanoseconds
            for index in 1...3 {
                try Data("save-\(wave)-\(index)".utf8).write(to: edit, options: .atomic)
            }
            let deadline = ContinuousClock.now + .seconds(10)
            while workspace.offline?.status.commit == pin && ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(10))
            }
            let result = try await ready(workspace)
            guard pin != result.status.commit, result.status.conflicts == 0 else {
                throw AstraError("Edit did not reach the other machine.")
            }
            samples.append(Int((DispatchTime.now().uptimeNanoseconds - started) / 1_000_000))
            pin = result.status.commit
        }
        pin = try await checkPartialRefresh(workspace, directory: directory,
                                            key: second.status.key, base: pin)
        pin = try await checkBusyRefresh(workspace, directory: directory)
        // Returning from a pinned version in Videos should resume the bound grant
        // without enabling fresh sync setup in this library.
        workspace.navigate(section: .video)
        await workspace.changeBranch(commit: pin)
        guard workspace.isPast, workspace.offline == nil else { throw AstraError("Sync followed a pin.") }
        await workspace.changeBranch()
        let returned = try await ready(workspace)
        guard workspace.library == .video, !workspace.canSyncFolder, returned.status.key == first.status.key else {
            throw AstraError("A library selection changed the bound folder.")
        }
        await workspace.changeBranch("main")
        guard workspace.offline == nil, workspace.branch == "main", !workspace.canSyncFolder,
              try Data(contentsOf: note) == Data("offline".utf8) else {
            throw AstraError("Branch switch did not leave a private working copy.")
        }
        workspace.sheet = .endpoint
        await workspace.changeBranch("shots")
        guard workspace.sheet == .endpoint, workspace.offline == nil else {
            throw AstraError("Resume interrupted workspace details.")
        }
        workspace.sheet = nil
        let deferred = try await ready(workspace)
        guard deferred.status.key == first.status.key, await workspace.disconnect() else {
            throw AstraError("Closing workspace details dropped the deferred resume.")
        }
        func reconnect() async throws {
            workspace.address = args[1]
            workspace.token = try Credentials.read(URL(fileURLWithPath: "tokens/worker.token"))
            workspace.branch = "shots"
            await workspace.connect()
            if let error = workspace.error { throw AstraError(error) }
        }
        let delayed = nested.appendingPathComponent("during-quit.txt")
        try Data("resume me".utf8).write(to: delayed, options: .atomic)
        let obsolete = nested.appendingPathComponent("retire-me.txt")
        try Data("old cut".utf8).write(to: obsolete, options: .atomic)
        guard SavedWorkingFolder.read(args[1])?.key == first.status.key else {
            throw AstraError("Missing saved folder preference.")
        }
        try await reconnect()
        let reopened = try await ready(workspace)
        guard reopened.status.directory == directory, reopened.status.commit != pin,
              reopened.selection.subtree == "work", reopened.resume, await workspace.disconnect() else {
            throw AstraError("The chosen folder did not follow reconnect.")
        }
        try FileManager.default.removeItem(at: obsolete)
        // Observe publication itself, before helper EOF. An immediate disconnect
        // can otherwise cancel the monitor before it clears the saved choice.
        var safeAtReview: Bool?
        let observer = workspace.$offline.sink { copy in
            if let copy, copy.status.phase == .review, safeAtReview == nil {
                safeAtReview = copy.resume && SavedWorkingFolder.read(args[1]) == nil
            }
        }
        try await reconnect()
        let deadline = ContinuousClock.now + .seconds(10)
        while workspace.sheet != .offline && ContinuousClock.now < deadline {
            if let error = workspace.error { throw AstraError(error) }
            try await Task.sleep(for: .milliseconds(50))
        }
        observer.cancel()
        guard safeAtReview == true, let review = workspace.offline, review.status.phase == .review, review.resume,
              review.status.sampleThere == ["editor/retire-me.txt"], review.status.deletesHere == 0,
              review.status.deletesThere == 1, review.status.commit == reopened.status.commit,
              SavedWorkingFolder.read(args[1]) == nil else {
            throw AstraError("Sync did not stop for the disconnected deletion.")
        }
        workspace.navigate()
        await workspace.reviewWorkingFolder(review, .settings(limit: 0, resume: true))
        guard workspace.offline == review, workspace.sheet == .offline else {
            throw AstraError("Changing settings bypassed deletion review.")
        }
        await workspace.reviewWorkingFolder(review, .confirmDeletions)
        let confirmed = try await ready(workspace)
        guard confirmed.status.commit != reopened.status.commit, workspace.folder == "work",
              confirmed.selection.subtree == "work", confirmed.status.key == reopened.status.key,
              SavedWorkingFolder.read(args[1])?.key == first.status.key else {
            throw AstraError("The reviewed deletion did not resume in the original folder.")
        }
        workspace.sheet = nil
        guard await workspace.pauseOffline(), SavedWorkingFolder.read(args[1]) == nil,
              await workspace.disconnect() else {
            throw AstraError("The chosen folder did not pause.")
        }
        try Data("paused edit".utf8).write(to: delayed, options: .atomic)
        try await reconnect()
        guard workspace.offline == nil, workspace.tree?.commit == confirmed.status.commit,
              await workspace.disconnect() else {
            throw AstraError("Explicitly paused folder restarted.")
        }
        print(#"{"resumed":true,"save_to_commit_ms":\#(samples)}"#)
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
