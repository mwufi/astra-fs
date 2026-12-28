// No app launch, provider registration, live helper, network or drive.
import Darwin
import Foundation

private func require(_ ok: Bool, line: UInt = #line) throws {
    if !ok { throw AstraError("Drive lifecycle check failed at line \(line)") }
}

private final class FakeDrive: DriveConnection, @unchecked Sendable {
    private let lock = NSLock()
    private let stopping = StopRequest()
    private var requests = 0
    private var exit: DriveExit?
    private let immediate: DriveExit?

    init(_ immediate: DriveExit? = nil) { self.immediate = immediate }
    var stops: Int { lock.withLock { requests } }
    var driveExit: DriveExit? { lock.withLock { exit } }
    func finish(_ result: DriveExit) { lock.withLock { exit = result } }
    func stop() {
        stopping.once {
            lock.withLock {
                requests += 1
                if let immediate { exit = immediate }
            }
        }
    }
}

@main struct LifecycleChecks {
    static func favoriteStates() throws {
        func state(_ favorite: String? = nil, writable: Bool = true, ejecting: Bool = false) throws -> DriveStatus {
            var wire: [String: Any] = [
                "path": "fixture", "ref": "main", "commit": String(repeating: "a", count: 64),
                "writable": writable, "pending": 0, "conflicts": 0, "retrying": false,
                "busy": false, "ejecting": ejecting, "received": 0
            ]
            if let favorite { wire["favorite"] = favorite }
            return try JSONDecoder().decode(DriveStatus.self, from: JSONSerialization.data(withJSONObject: wire))
        }
        let old = try state()
        let clean = try state("clear")
        let outside = try state("outside")
        try require(old.favoriteWarning == nil && old.summary == clean.summary)
        try require(clean.favoriteWarning == nil && clean.summary == "Synced")
        try require(outside.favoriteWarning?.contains("Astra FS") == true)
        try require(outside.favoriteWarning?.contains("Files") == true && outside.summary != "Synced")
        try require(try state("outside", writable: false).favoriteWarning?.contains("read-only") == true)
        try require(try state("unavailable").favoriteWarning != nil)
        let eject = try state("outside", ejecting: true)
        try require(eject.favoriteWarning == nil && eject.disconnecting)
    }

    @MainActor
    static func outcomes(_ root: URL) async throws {
        try require(DriveExit(status: 0, reason: .exit) == .clean)
        try require(DriveExit(status: 2, reason: .exit) == .pending)
        try require(DriveExit(status: 2, reason: .uncaughtSignal) == .unknown)
        try require(DriveExit(status: 1, reason: .exit) == .unknown)
        let repeated = FakeDrive()
        DispatchQueue.concurrentPerform(iterations: 32) { _ in repeated.stop() }
        try require(repeated.stops == 1)

        for result in [DriveExit.clean, .pending, .unknown] {
            let helper = FakeDrive(result)
            let workspace = Workspace(testDrive: helper)
            workspace.mounted = root
            let closed = await workspace.disconnect()
            try require(closed == (result == .clean))
            if !closed { workspace.report(CancellationError()) }
            try require(workspace.error == result.warning && workspace.mounted == nil)
            try require(workspace.uncertainDrive == (result == .unknown))
            try require(workspace.canOpenDrive == (result != .unknown) && !workspace.ejectRequested)
            try require(helper.stops == 1)
            // An older termination callback cannot change a later outcome.
            let stale = FakeDrive(.unknown)
            stale.stop()
            workspace.finishDrive(stale)
            try require(workspace.error == result.warning)
            workspace.error = nil // closing a transient alert keeps the reminder
            try require(workspace.driveRecovery?.warning == result.warning)
            workspace.dismissSaveReminder()
            try require(workspace.driveRecovery == (result == .unknown ? .unknown : nil))
            if result == .unknown {
                do {
                    _ = try await workspace.attachDrive()
                    throw AstraError("Automatic remount was not blocked")
                } catch {
                    try require(error.localizedDescription == DriveExit.unknownWarning)
                }
            }
        }

        // Reverse the order by delivering termination while the eject poll sleeps.
        let helper = FakeDrive()
        let workspace = Workspace(testDrive: helper)
        workspace.mounted = root
        let task = Task { await workspace.disconnect() }
        while helper.stops == 0 { await Task.yield() }
        helper.finish(.pending)
        try require(!workspace.finishDrive(helper))
        try require(!(await task.value))
        try require(workspace.error == DriveExit.pending.warning && !workspace.uncertainDrive)
        try require(workspace.driveSummary == "Check saves" && workspace.canOpenDrive && !workspace.locked)

        let stalled = FakeDrive()
        let busy = Workspace(testDrive: stalled)
        busy.mounted = root
        busy.openDocument(root.appendingPathComponent("Connect to Astra FS.astradrive", isDirectory: false))
        try require(busy.busy == nil && busy.sheet == nil && stalled.stops == 0)
        let polling = Task { await busy.unmount() }
        while stalled.stops == 0 { await Task.yield() }
        polling.cancel()
        try require(!(await polling.value) && busy.mounted == root)
        try require(busy.driveClosing && busy.ejectRequested && !busy.canOpenDrive && !busy.locked)
        try require(busy.driveSummary == "Eject requested…")
        try require(!(await busy.unmount()) && stalled.stops == 1)
        do {
            _ = try await busy.attachDrive()
            throw AstraError("Reopened an ejecting drive")
        } catch {
            try require(error.localizedDescription.contains("finish ejecting"))
        }
        stalled.finish(.clean)
        try require(await busy.unmount())
        try require(stalled.stops == 1 && busy.mounted == nil && !busy.driveClosing && busy.canOpenDrive)
    }

    static func shortcut(_ root: URL) async throws {
        let parent = root.appendingPathComponent("Sidebar", isDirectory: true)
        let favorite = parent.appendingPathComponent("Astra FS", isDirectory: true)
        let files = favorite.appendingPathComponent("Files", isDirectory: true)
        for dir in [parent, favorite, files] {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false,
                                                    attributes: [.posixPermissions: 0o700])
        }
        let name = "Connect to Astra FS.astradrive"
        let url = files.appendingPathComponent(name, isDirectory: false)
        let old = favorite.appendingPathComponent(name, isDirectory: false)
        let data = Data(#"{"action":"connect","v":1}"#.utf8)
        for file in [url, old] {
            try data.write(to: file, options: .withoutOverwriting)
            try require(chmod(file.path, 0o600) == 0)
            try require(Companion.isDriveShortcut(file, in: favorite))
        }
        let lease = open(parent.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY)
        try require(lease >= 0)
        defer { close(lease) }
        try require(flock(lease, LOCK_EX | LOCK_NB) == 0)
        try require(!Companion.isDriveShortcut(url, in: favorite))
        try require(!Companion.isDriveShortcut(old, in: favorite))
        try require(flock(lease, LOCK_UN) == 0)
        try require(Companion.isDriveShortcut(url, in: favorite))
        try require(!Companion.isDriveShortcut(root.appendingPathComponent(name, isDirectory: false), in: favorite))
        try require(chmod(url.path, 0o644) == 0)
        try require(!Companion.isDriveShortcut(url, in: favorite))
        try FileManager.default.removeItem(at: url)
        try FileManager.default.createSymbolicLink(at: url, withDestinationURL: old)
        try require(!Companion.isDriveShortcut(url, in: favorite))

        let verifier = DriveShortcutVerifier()
        let release = DispatchSemaphore(value: 0)
        let started = ContinuousClock.now
        let blocked = await verifier.verify(timeout: 0.05) {
            _ = release.wait(timeout: .now() + 4)
            return true
        }
        try require(!blocked && ContinuousClock.now - started < .seconds(2))
        try require(!(await verifier.verify { true }))  // no additional blocked worker
        release.signal()
        for _ in 0..<200 {
            if await verifier.verify({ true }) { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw AstraError("Timed-out shortcut lookup did not release its slot")
    }

    static func main() async {
        do {
            try require(CommandLine.arguments.count == 2)
            let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            try require(root.lastPathComponent.hasPrefix("astra-lifecycle-"))
            try favoriteStates()
            try await outcomes(root)
            try await shortcut(root)
            print("PASS drive lifecycle")
        } catch {
            print(error.localizedDescription)
            exit(1)
        }
    }
}
