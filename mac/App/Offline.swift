import Foundation

// An explicitly chosen, bounded working copy. The workspace remains live even
// without a mount. No file protocol, stub or kernel extension is involved.
struct OfflineSelection: Sendable, Equatable {
    let branch: String
    let subtree: String
    let commit: String
    let fileLimit: Int64

    var location: String { subtree.isEmpty ? branch : branch + " / " + subtree }

    func estimate(_ tree: FileTree) -> (bytes: Int64, files: Int, deferred: Int) {
        let prefix = subtree.isEmpty ? "" : subtree + "/"
        var bytes: Int64 = 0
        var files = 0, deferred = 0
        for file in tree.entries where file.isFile && file.path.utf8.starts(with: prefix.utf8) {
            guard let size = file.size, size >= 0,
                  !file.path.split(separator: "/").contains(where: { $0.hasPrefix(".") }) else { continue }
            if fileLimit > 0 && size > fileLimit {
                deferred += 1
            } else {
                files += 1
                bytes = bytes > Int64.max - size ? Int64.max : bytes + size
            }
        }
        return (bytes, files, deferred)
    }
}

struct OfflineStatus: Decodable, Sendable, Equatable {
    enum Phase: String, Decodable, Sendable {
        case starting, syncing, ready, retrying, stopping, changed, moved, blocked, space
    }
    let key: String
    let commit: String
    var phase: Phase
    let skipped: Int
    let conflicts: Int

    static func parse(_ data: Data, key: String? = nil) throws -> Self {
        let state = try JSONDecoder().decode(Self.self, from: data)
        guard validID(state.key), key == nil || key == state.key, validID(state.commit),
              state.skipped >= 0, state.conflicts >= 0 else { throw AstraError("Invalid folder status.") }
        return state
    }

    var paused: Bool { [.changed, .moved, .blocked, .space].contains(phase) }

    var directory: URL {
        let home = NSHomeDirectory()
        let path = ["/tmp/", "/var/"].contains(where: { home.hasPrefix($0) }) ? "/private" + home : home
        return URL(fileURLWithPath: path, isDirectory: true)
            .appendingPathComponent(".astra-fs/Offline/\(key)/Astra Offline", isDirectory: true)
    }

    var title: String {
        switch phase {
        case .starting: return "Checking offline files…"
        case .syncing: return "Syncing offline files…"
        case .ready: return conflicts > 0 ? "Check conflict copies" : "Offline folder"
        case .retrying: return "Reconnecting folder…"
        case .stopping: return "Pausing folder…"
        default: return "Offline sync paused"
        }
    }

    var reason: String {
        switch phase {
        case .changed: return "The branch changed before sync started. Refresh and review the folder again."
        case .moved: return "The remote folder moved or was removed. Your local files are still on this Mac."
        case .space: return "Free up space on this Mac or choose a smaller folder."
        case .blocked: return "Check your access, disk space and folder contents. Links and conflicting names can stop sync."
        case .retrying: return "Changes stay on this Mac while Astra FS retries."
        case .starting: return "Checking for changes on both sides."
        case .stopping: return "Finishing the current sync pass."
        case .syncing: return "Applying changes on both sides."
        case .ready: return "Last checked at revision \(commit.prefix(10))."
        }
    }
}

struct OfflineCopy: Sendable, Equatable {
    let selection: OfflineSelection
    var status: OfflineStatus
}

extension Companion {
    func startOffline(_ selection: OfflineSelection, origin: SessionOrigin, personal: Bool) async throws -> OfflineStatus {
        guard validBranch(selection.branch), validID(selection.commit),
              selection.subtree.isEmpty || validPath(selection.subtree),
              let script = Bundle.main.url(forResource: "offline", withExtension: "py", subdirectory: "Workspace"),
              let python = await Self.supportedPython() else {
            throw AstraError("Offline folders require the full app and Python 3.10+ with SQLite.")
        }
        let config: [String: Any] = [
            "origin": origin.url.absoluteString, "token": origin.token, "personal": personal,
            "branch": selection.branch, "subtree": selection.subtree, "fileLimit": selection.fileLimit,
            "commit": selection.commit
        ]
        let message = try JSONSerialization.data(withJSONObject: config)
        guard message.count < 32768 else { throw AstraError("Choose a shorter folder name.") }
        let first = try await start(python, ["-IB", script.path], token: String(decoding: message, as: UTF8.self),
                                    failure: "Could not open the offline folder. Check its location and permissions, then close any other copy of Astra FS using it.")
        let state = try OfflineStatus.parse(first)
        guard state.phase == .starting, state.commit == selection.commit else {
            throw AstraError("Unexpected offline folder selection.")
        }
        return state
    }
}
