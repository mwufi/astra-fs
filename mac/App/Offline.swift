import Foundation
import CoreServices
import CryptoKit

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
        case starting, syncing, ready, retrying, stopping, changed, moved, blocked, space, review, history
    }
    let key: String
    let commit: String
    var phase: Phase
    let skipped: Int
    let conflicts: Int
    let deferredConflicts: Int
    var deletesHere: Int?
    var deletesThere: Int?
    var reviewKey: String?
    var sampleHere: [String]?
    var sampleThere: [String]?
    var busyCount: Int?

    static func parse(_ data: Data, key: String? = nil) throws -> Self {
        let state = try JSONDecoder().decode(Self.self, from: data)
        guard validID(state.key), key == nil || key == state.key, validID(state.commit),
              state.conflicts >= 0, state.deferredConflicts >= 0, state.skipped >= state.deferredConflicts else { throw AstraError("Invalid folder status.") }
        if let busy = state.busyCount, busy < 1 || state.phase != .retrying {
            throw AstraError("Invalid open file count.")
        }
        if state.phase == .review {
            guard let here = state.deletesHere, here >= 0, let there = state.deletesThere, there >= 0,
                  here > 0 || there > 0, let review = state.reviewKey, validID(review),
                  let local = state.sampleHere, local.count <= min(here, 3), local.allSatisfy(validPath),
                  let remote = state.sampleThere, remote.count <= min(there, 3), remote.allSatisfy(validPath)
            else { throw AstraError("Invalid folder review.") }
        }
        return state
    }

    var paused: Bool { [.changed, .moved, .blocked, .space, .review, .history].contains(phase) }

    var attention: Bool { paused || deferredConflicts > 0 || conflicts > 0 }

    var deferredDownloads: String? {
        guard skipped > 0 else { return nil }
        return skipped == 1 ? "1 download deferred" : "\(skipped) downloads deferred"
    }

    var sidebarTitle: String {
        if phase == .ready && !attention && skipped > 0 { return "\(skipped) over limit" }
        if phase == .ready && !attention { return "Eligible files synced" }
        return title
    }

    var icon: String {
        if attention { return "exclamationmark.triangle" }
        if phase == .ready && skipped > 0 { return "info.circle" }
        return phase == .ready ? "checkmark.circle" : "arrow.triangle.2.circlepath"
    }

    var directory: URL {
        let home = NSHomeDirectory()
        let path = ["/tmp/", "/var/"].contains(where: { home.hasPrefix($0) }) ? "/private" + home : home
        return URL(fileURLWithPath: path, isDirectory: true)
            .appendingPathComponent(".astra-fs/Offline/\(key)/Astra Offline", isDirectory: true)
    }

    var title: String {
        switch phase {
        case .starting: return "Checking files…"
        case .syncing: return "Syncing changes…"
        case .ready:
            if deferredConflicts > 0 { return "Unsent edits" }
            if conflicts > 0 { return "Check conflict copies" }
            return skipped > 0 ? "Eligible files synced with limits" : "Eligible files up to date"
        case .retrying: return busyCount == nil ? "Reconnecting folder…" : "Waiting for open files"
        case .stopping: return "Pausing folder…"
        case .review: return "Review deletions"
        default: return "Sync paused"
        }
    }

    var reason: String {
        switch phase {
        case .review:
            return "Files changed while sync was paused. Review what would be removed before resuming."
        case .changed: return "The branch changed before sync started. Refresh and review the folder again."
        case .history: return "The branch history moved backward or could not be verified. Sync is paused. Keep this folder and its sync state. Restore the newer branch head or start a new working folder."
        case .moved: return "The remote folder moved or was removed. Your local files are still on this Mac."
        case .space: return "Free up space on this Mac or choose a smaller folder."
        case .blocked: return "Check your access, disk space and folder contents. Links and conflicting names can stop sync."
        case .retrying:
            if let count = busyCount {
                let pending = count == 1 ? "One update is waiting" : "\(count) updates are waiting"
                return "\(pending). Close the open files in your editor. Astra FS will retry automatically."
            }
            return "Changes stay on this Mac while Astra FS retries."
        case .starting: return "Checking for changes on both sides."
        case .stopping: return "Finishing the current sync pass."
        case .syncing: return "Applying changes on both sides."
        case .ready: return "Last synced at revision \(commit.prefix(10))."
        }
    }
}

struct OfflineCopy: Sendable, Equatable {
    let selection: OfflineSelection
    var status: OfflineStatus
    var resume = false
}

// The immutable helper key binds a specific credential, branch and folder.
// Preferences may request a resume, but never authorize adopting a new copy.
struct SavedWorkingFolder: Codable {
    let key: String
    let branch: String
    let subtree: String
    let fileLimit: Int64

    static func slot(_ workspace: String) -> String {
        "working-folder.v1." + digestString(SHA256.hash(data: Data(workspace.utf8)))
    }

    static func read(_ workspace: String) -> Self? {
        guard let data = UserDefaults.standard.data(forKey: slot(workspace)) else { return nil }
        guard data.count < 32768,
              let choice = try? JSONDecoder().decode(Self.self, from: data),
              validID(choice.key), validBranch(choice.branch),
              choice.subtree.isEmpty || validPath(choice.subtree),
              [0, 32 << 20, 256 << 20, 1 << 30].contains(choice.fileLimit) else {
            clear(workspace)
            return nil
        }
        return choice
    }

    static func clear(_ workspace: String) {
        UserDefaults.standard.removeObject(forKey: slot(workspace))
    }

    func save(_ workspace: String) {
        if let data = try? JSONEncoder().encode(self) {
            UserDefaults.standard.set(data, forKey: Self.slot(workspace))
        }
    }
}

extension Companion {
    func startOffline(_ selection: OfflineSelection, origin: SessionOrigin, personal: Bool,
                      resumeKey: String? = nil, approvedDeletes: String? = nil) async throws -> OfflineStatus {
        guard validBranch(selection.branch), validID(selection.commit),
              selection.subtree.isEmpty || validPath(selection.subtree),
              let script = Bundle.main.url(forResource: "offline", withExtension: "py", subdirectory: "Workspace"),
              let python = await Self.supportedPython() else {
            throw AstraError("Offline folders require the full app and Python 3.10+ with SQLite.")
        }
        var config: [String: Any] = [
            "origin": origin.url.absoluteString, "token": origin.token, "personal": personal,
            "branch": selection.branch, "subtree": selection.subtree, "fileLimit": selection.fileLimit,
            "commit": selection.commit, "notifyChanges": true, "reviewDeletes": true, "quietPolling": true
        ]
        if let resumeKey { config["resumeKey"] = resumeKey }
        if let approvedDeletes { config["approvedDeletes"] = approvedDeletes }
        let message = try JSONSerialization.data(withJSONObject: config)
        guard message.count < 32768 else { throw AstraError("Choose a shorter folder name.") }
        let first = try await start(python, ["-IB", script.path],
                                    failure: "Could not open the offline folder. Check its location and permissions, then close any other copy of Astra FS using it.",
                                    configuration: message + Data([10]))
        let state = try OfflineStatus.parse(first, key: resumeKey)
        guard state.phase == .starting, state.commit == selection.commit else {
            throw AstraError("Unexpected offline folder selection.")
        }
        return state
    }
}

// FSEvents is a latency hint. Every actual edit is discovered by the same
// guarded two-way scan used on launch, on a dropped event and on a timer.
final class WorkingFolderWatch {
    private let stream: FSEventStreamRef
    private let signal: FileHandle

    // The pipe is non-blocking. Lost hints only delay the next full scan.
    private static func notify(_ handle: FileHandle, _ value: UInt8) {
        var byte = value
        _ = Darwin.write(handle.fileDescriptor, &byte, 1)
    }

    init?(directory: URL, helper: Companion) {
        guard let signal = helper.changeSignal() else { return nil }
        var context = FSEventStreamContext(
            version: 0, info: Unmanaged.passUnretained(signal).toOpaque(),
            retain: { info in
                guard let info else { return nil }
                _ = Unmanaged<FileHandle>.fromOpaque(info).retain()
                return info
            }, release: { info in
                if let info { Unmanaged<FileHandle>.fromOpaque(info).release() }
            }, copyDescription: nil)
        let callback: FSEventStreamCallback = { _, info, _, _, _, _ in
            guard let info else { return }
            let handle = Unmanaged<FileHandle>.fromOpaque(info).takeUnretainedValue()
            WorkingFolderWatch.notify(handle, 1)
        }
        let created = withExtendedLifetime(signal) {
            FSEventStreamCreate(nil, callback, &context, [directory.path] as CFArray,
                                FSEventStreamEventId(kFSEventStreamEventIdSinceNow), 0.1,
                                FSEventStreamCreateFlags(kFSEventStreamCreateFlagWatchRoot))
        }
        guard let created else { return nil }
        FSEventStreamSetDispatchQueue(created, DispatchQueue.main)
        guard FSEventStreamStart(created) else {
            FSEventStreamInvalidate(created)
            FSEventStreamRelease(created)
            return nil
        }
        stream = created
        self.signal = signal
        Self.notify(signal, 2)
    }

    deinit {
        FSEventStreamStop(stream)
        Self.notify(signal, 0)
        FSEventStreamInvalidate(stream)
        FSEventStreamRelease(stream)
    }
}
