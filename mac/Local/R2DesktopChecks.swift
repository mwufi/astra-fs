// Headless entry point for a disposable .app. Both helpers are found via Bundle.main.
import Foundation
import Darwin

@main
struct R2DesktopChecks {
    @MainActor
    static func ready(_ workspace: Workspace, after previous: String? = nil) async throws -> OfflineStatus {
        let deadline = ContinuousClock.now + .seconds(25)
        while ContinuousClock.now < deadline {
            if let error = workspace.error { throw AstraError(error) }
            if let state = workspace.offline?.status {
                if state.paused { throw AstraError(state.reason) }
                if state.phase == .ready, state.commit != previous, state.commit == workspace.tree?.commit {
                    return state
                }
            }
            try await Task.sleep(for: .milliseconds(50))
        }
        throw AstraError("Working folder did not converge with the desktop tree.")
    }

    // Check both helper locks while the parent is still alive. Parent exit would
    // otherwise mask a missing stop by closing the same pipes.
    static func released(_ directory: URL) async throws {
        let fd = open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard fd >= 0 else { throw AstraError("Helper directory missing.") }
        defer { close(fd) }
        let deadline = ContinuousClock.now + .seconds(10)
        while flock(fd, LOCK_EX | LOCK_NB) != 0 {
            guard errno == EWOULDBLOCK, ContinuousClock.now < deadline else {
                throw AstraError("Helper still held a directory lock after disconnect.")
            }
            try await Task.sleep(for: .milliseconds(50))
        }
    }

    @MainActor
    static func run(_ workspace: Workspace, profile: R2Location, secret: R2Secret, resume: Bool) async throws {
        await workspace.connectR2(profile, secret: secret, rememberKey: false, skipMount: true)
        guard workspace.r2 == profile, let api = workspace.api, let tree = workspace.tree,
              api.origin.url.host == "127.0.0.1", workspace.mounted == nil, workspace.savedR2.isEmpty else {
            throw AstraError(workspace.error ?? "No private R2 session.")
        }
        let identity = "r2/" + profile.id
        if resume {
            // connectR2 must restore the saved choice without an explicit start.
            guard let copy = workspace.offline, copy.resume, copy.selection.subtree == "work",
                  copy.status.key == SavedWorkingFolder.read(identity)?.key else {
                throw AstraError(workspace.error ?? "Working folder did not resume on R2 reconnect.")
            }
        } else {
            workspace.navigate("work")
            let choice = OfflineSelection(branch: "main", subtree: "work", commit: tree.commit, fileLimit: 32 << 20)
            await workspace.startOffline(choice, resume: true, showInFinder: false)
            let first = try await ready(workspace)
            let file = first.directory.appendingPathComponent("sample.bin")
            guard first.commit == tree.commit,
                  try Data(contentsOf: file) == Data(contentsOf: URL(fileURLWithPath: "seed/work/sample.bin")) else {
                throw AstraError("Initial R2 download failed.")
            }
            try Data(contentsOf: URL(fileURLWithPath: "edit.bin")).write(to: file, options: .atomic)
        }
        guard let base = workspace.offline?.selection.commit else { throw AstraError("Missing local folder.") }
        let result = try await ready(workspace, after: base)
        if !resume {
            // The helper pushes cumulative traffic on a two-second timer.
            let deadline = ContinuousClock.now + .seconds(8)
            while (workspace.r2Traffic?.pack_bytes ?? 0) == 0 && ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(50))
            }
            guard let meter = workspace.r2Traffic, meter.pack_bytes > 0,
                  meter.received_bytes == meter.pack_bytes + meter.metadata_bytes else {
                throw AstraError("Missing desktop R2 read counters.")
            }
        }
        guard !result.attention, result.skipped == 0, await workspace.disconnect(),
              !workspace.connected, workspace.offline == nil, workspace.r2 == nil, workspace.r2Traffic == nil,
              SavedWorkingFolder.read(identity)?.key == result.key, UserDefaults.standard.synchronize() else {
            throw AstraError("Incomplete working folder sync or disconnect.")
        }
        try await released(result.directory)
        try await released(profile.home)
        guard !FileManager.default.fileExists(atPath: profile.home.appendingPathComponent("access/port").path) else {
            throw AstraError("Gateway port was still published after disconnect.")
        }
        print(result.commit)
    }

    @MainActor
    static func main() async {
        let args = CommandLine.arguments
        func physical(_ path: String) -> String? {
            guard let resolved = realpath(path, nil) else { return nil }
            defer { free(resolved) }
            return String(cString: resolved)
        }
        guard let root = physical(FileManager.default.currentDirectoryPath),
              args.count == 2, ["edit", "resume"].contains(args[1]),
              Bundle.main.bundleIdentifier?.hasPrefix("dev.astrafs.r2-test.") == true,
              physical(NSHomeDirectory()) == root + "/home",
              physical(Bundle.main.bundlePath) == root + "/Astra FS.app" else { exit(2) }
        let workspace = Workspace()
        do {
            let input = FileHandle.standardInput.readDataToEndOfFile()
            let profile = try JSONDecoder().decode(R2Location.self, from: input)
            let secret = try JSONDecoder().decode(R2Secret.self, from: input)
            guard let suffix = profile.home.path.range(of: "/Library/Application Support/Astra FS/R2/"),
                  physical(String(profile.home.path[..<suffix.lowerBound])) == root + "/home" else { exit(3) }
            try await run(workspace, profile: profile, secret: secret, resume: args[1] == "resume")
        } catch {
            await workspace.disconnect()
            FileHandle.standardError.write(Data("R2 desktop check failed. \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
