// Run from the isolated, headless desktop test bundle only. The two phases
// deliberately use fresh app processes and the same private test home.
import Foundation
import Darwin

@main
struct WorkingFolderChecks {
    @MainActor
    static func run(_ workspace: Workspace) async throws {
        let args = CommandLine.arguments
        let folder = "Shared/Working"
        func physical(_ path: String) -> String? {
            guard let resolved = realpath(path, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
        guard let home = physical(NSHomeDirectory()), home == physical(FileManager.default.currentDirectoryPath),
              home.hasPrefix("/private/tmp/astra-work-test-") else { throw AstraError("Expected a test home.") }
        guard args.count == 3, ["first", "reopen"].contains(args[1]),
              args[2].hasPrefix("http://127.0.0.1:"),

              Bundle.main.bundleIdentifier?.hasPrefix("dev.astrafs.synthetic.working.") == true,
              let token = readLine() else { throw AstraError("Expected an isolated working-folder test.") }
        workspace.address = args[2]
        workspace.token = token
        await workspace.connect()
        guard workspace.error == nil, let tree = workspace.tree, workspace.mounted == nil,
              !workspace.canSyncFolder, workspace.canSync(folder) else {
            throw AstraError("Unexpected desktop grant.")
        }

        func ready(after pin: String? = nil) async throws -> OfflineCopy {
            let deadline = ContinuousClock.now + .seconds(90)
            while ContinuousClock.now < deadline {
                if let error = workspace.error { throw AstraError(error) }
                if let copy = workspace.offline {
                    guard !copy.status.paused, !copy.status.attention, copy.selection.subtree == folder,
                          copy.resume else { throw AstraError("Unexpected working-folder state.") }
                    if copy.status.phase == .ready && copy.status.commit != pin { return copy }
                }
                try await Task.sleep(for: .milliseconds(20))
            }
            throw AstraError("Working folder did not converge.")
        }

        func checkCopy(_ copy: OfflineCopy) throws -> URL {
            let root = copy.status.directory
            guard copy.status.skipped == 1, root.path.hasPrefix(home + "/.astra-fs/Offline/"),
                  !FileManager.default.fileExists(atPath: root.appendingPathComponent("cloud.bin").path)
            else { throw AstraError("Unexpected local materialization.") }
            return root
        }

        let phase = args[1]
        var elapsed = 0
        let result: OfflineCopy
        if phase == "first" {
            guard workspace.offline == nil else { throw AstraError("New test already bound.") }
            workspace.navigate(folder)
            let choice = OfflineSelection(branch: "main", subtree: folder, commit: tree.commit, fileLimit: 32 << 20)
            await workspace.startOffline(choice, resume: true)
            let first = try await ready()
            let root = try checkCopy(first)
            let text = root.appendingPathComponent("note.txt")
            guard try Data(contentsOf: text) == Data("from agent A\n".utf8)
            else { throw AstraError("Incorrect initial file.") }
            let start = DispatchTime.now().uptimeNanoseconds
            try Data("edited on Mac\n".utf8).write(to: text, options: .atomic)
            result = try await ready(after: first.status.commit)
            elapsed = Int((DispatchTime.now().uptimeNanoseconds - start) / 1_000_000)
            guard await workspace.disconnect(), UserDefaults.standard.synchronize() else {
                throw AstraError("Failed to persist the working folder choice.")
            }
            try Data("while disconnected\n".utf8).write(to: root.appendingPathComponent("offline.txt"),
                                                          options: .atomic)
        } else {
            guard workspace.offline != nil else { throw AstraError("Resume was not requested.") }
            result = try await ready()
            let root = try checkCopy(result)
            guard try Data(contentsOf: root.appendingPathComponent("note.txt")) == Data("from agent B\n".utf8),
                  try Data(contentsOf: root.appendingPathComponent("offline.txt")) == Data("while disconnected\n".utf8),
                  await workspace.pauseOffline(), await workspace.disconnect() else {
                throw AstraError("Peer edit or offline edit did not converge.")
            }
        }
        let row: [String: Any] = ["phase": phase, "commit": result.status.commit,
                                  "deferred": result.status.skipped, "save_to_commit_ms": elapsed]
        print(String(decoding: try JSONSerialization.data(withJSONObject: row), as: UTF8.self))
    }

    @MainActor
    static func main() async {
        let workspace = Workspace()
        do { try await run(workspace) }
        catch {
            await workspace.disconnect()
            // No user paths, endpoint or credentials go into the lab log.
            let error = (error as? AstraError)?.errorDescription ?? "Unexpected desktop error"
            FileHandle.standardError.write(Data("Working folder check failed. \(error)\n".utf8))
            exit(1)
        }
    }
}
