// Headless entry point for the disposable bundle in test_review_disconnect.py.
import Darwin
import Foundation

@main
struct ReviewDisconnectChecks {
    @MainActor
    static func run(_ workspace: Workspace) async throws {
        let args = CommandLine.arguments
        func physical(_ path: String) -> String? {
            guard let resolved = realpath(path, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
        guard args.count == 3, args[1].hasPrefix("http://127.0.0.1:"),
              Bundle.main.bundleIdentifier?.hasPrefix("dev.astrafs.synthetic.review.") == true,
              let home = physical(NSHomeDirectory()),
              home == physical(FileManager.default.currentDirectoryPath + "/mac"),
              home.hasPrefix("/private/"), let token = readLine() else {
            throw AstraError("Expected a private review test.")
        }

        let saved = SavedWorkingFolder.read(args[1])
        workspace.address = args[1]
        workspace.token = token
        workspace.branch = "shots"
        await workspace.connect()
        guard workspace.error == nil, let tree = workspace.tree, workspace.mounted == nil else {
            throw AstraError("Could not connect the test workspace.")
        }
        func wait(for phase: OfflineStatus.Phase) async throws -> OfflineCopy {
            let deadline = ContinuousClock.now + .seconds(15)
            while ContinuousClock.now < deadline, let copy = workspace.offline {
                if copy.status.phase == phase { return copy }
                if copy.status.paused { break }
                try await Task.sleep(for: .milliseconds(10))
            }
            throw AstraError("Expected working folder phase \(phase.rawValue).")
        }

        switch args[2] {
        case "bind":
            workspace.navigate("work")
            let selection = OfflineSelection(branch: "shots", subtree: "work", commit: tree.commit,
                                             fileLimit: 32 << 20)
            await workspace.startOffline(selection, resume: true)
            let copy = try await wait(for: .ready)
            guard await workspace.disconnect(), SavedWorkingFolder.read(args[1])?.key == copy.status.key else {
                throw AstraError("Missing initial saved choice.")
            }
        case "review":
            // Do not wait for the sheet or helper exit. Disconnect on the first terminal status.
            let copy = try await wait(for: .review)
            guard saved?.key == copy.status.key, copy.status.deletesHere == 1,
                  copy.status.sampleHere == ["note.txt"], copy.status.deletesThere == 0,
                  await workspace.disconnect() else {
                throw AstraError("Expected review of the peer deletion before disconnect.")
            }
        case "unknown":
            let copy = try await wait(for: .blocked)
            guard saved?.key == copy.status.key, !copy.resume, copy.status.reviewKey == nil,
                  SavedWorkingFolder.read(args[1]) == nil, await workspace.disconnect() else {
                throw AstraError("Unrecognized status must pause without authorizing resume.")
            }
        case "reopen":
            guard saved == nil, workspace.offline == nil, await workspace.disconnect() else {
                throw AstraError("Disconnect during deletion review retained automatic resume.")
            }
        default:
            throw AstraError("Unexpected test phase.")
        }
        guard UserDefaults.standard.synchronize() else { throw AstraError("Could not flush preferences.") }
    }

    @MainActor
    static func main() async {
        let workspace = Workspace()
        do { try await run(workspace) }
        catch {
            _ = await workspace.pauseOffline()
            await workspace.disconnect()
            let message = (error as? AstraError)?.errorDescription ?? "Unexpected review failure"
            FileHandle.standardError.write(Data("\(message)\n".utf8))
            exit(1)
        }
    }
}
