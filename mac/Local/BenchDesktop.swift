// The synthetic benchmark runs a real Workspace in a fresh .app, without
// opening Finder, mounting a volume or consulting the user's Keychain.
import Foundation
import Darwin

@main
struct BenchDesktop {
    @MainActor
    static func run(_ workspace: Workspace) async throws {
        func physical(_ path: String) -> String? {
            guard let resolved = realpath(path, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
        guard let home = physical(NSHomeDirectory()), home == physical(FileManager.default.currentDirectoryPath),
              home.hasPrefix("/private/tmp/astra-local-pair-"),
              Bundle.main.bundleIdentifier?.hasPrefix("dev.astrafs.synthetic.working.") == true,
              CommandLine.arguments.count == 2, CommandLine.arguments[1].hasPrefix("http://127.0.0.1:"),
              let token = readLine() else { throw AstraError("Expected an isolated benchmark.") }
        let stop = home + "/stop-bench"
        workspace.address = CommandLine.arguments[1]
        workspace.token = token
        await workspace.connect(skipMount: true)
        guard workspace.canSyncFolder, let tree = workspace.tree else { throw AstraError("Grant unavailable.") }
        let choice = OfflineSelection(branch: "main", subtree: "", commit: tree.commit, fileLimit: 32 << 20)
        await workspace.startOffline(choice)
        let deadline = ContinuousClock.now + .seconds(160)
        var previous = ""
        while getppid() != 1 && !FileManager.default.fileExists(atPath: stop) {
            guard ContinuousClock.now < deadline, workspace.error == nil, let copy = workspace.offline,
                  !copy.status.attention, workspace.mounted == nil else { throw AstraError("Unexpected sync state.") }
            let state = copy.status
            if state.phase == .ready && state.commit != previous {
                guard state.skipped == 1, state.directory.path.hasPrefix(home + "/.astra-fs/Offline/") else {
                    throw AstraError("Unexpected local copy.")
                }
                previous = state.commit
                let row = ["key": state.key, "commit": state.commit]
                FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: row) + Data([10]))
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        guard await workspace.disconnect() else { throw AstraError("Disconnect failed.") }
    }

    @MainActor
    static func main() async {
        let workspace = Workspace()
        do { try await run(workspace) }
        catch {
            await workspace.disconnect()
            let issue = (error as? AstraError)?.errorDescription ?? "Unexpected desktop error"
            FileHandle.standardError.write(Data("Desktop benchmark failed. \(issue)\n".utf8))
            exit(1)
        }
    }
}
