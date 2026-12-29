// Built only by check-presentation.sh. Never launch the app, open Finder, load a
// key, or submit a request. Use the real profile codec against in-memory defaults.
import AppKit
import SwiftUI

final class UserDefaults {
    static let standard = UserDefaults()
    private var values: [String: Any] = [:]
    func set(_ value: Any, forKey key: String) { values[key] = value }
    func removeObject(forKey key: String) { values.removeValue(forKey: key) }
    func string(forKey key: String) -> String? { values[key] as? String }
    func stringArray(forKey key: String) -> [String]? { values[key] as? [String] }
    func data(forKey key: String) -> Data? { values[key] as? Data }
    func bool(forKey key: String) -> Bool { values[key] as? Bool ?? false }
}

private let pin = String(repeating: "a", count: 64)
private let folderName = "node_modules"

extension Workspace {
    fileprivate func populate(_ profile: R2Location, empty: Bool = false) throws {
        let origin = try SessionOrigin(address: "http://127.0.0.1:1", token: "astra_v1_" + pin)
        api = WorkspaceAPI(origin: origin)
        local = Companion(local: true)
        r2 = profile
        r2Traffic = empty ? nil : DesktopPresentationChecks.sampleTraffic
        branches = [branch]
        access = Access(branch: branch, subtree: nil, fork: false, max_upload: 1048576)
        let files = [
            RemoteFile(path: folderName, kind: "dir", mtime: 0, mode: 493, size: nil),
            RemoteFile(path: folderName + "/package.js", kind: "file", mtime: 1, mode: 420, size: 19205),
            RemoteFile(path: "footage.mp4", kind: "file", mtime: 2, mode: 420, size: 2150293341),
            RemoteFile(path: "scenes.blend", kind: "file", mtime: 3, mode: 420, size: 50293341),
            RemoteFile(path: "film.json", kind: "file", mtime: 4, mode: 420, size: 293341),
            RemoteFile(path: "notes.md", kind: "file", mtime: 5, mode: 420, size: 23341)
        ]
        tree = try FileTree(commit: pin, entries: empty ? [] : files).validated(ref: branch)
    }

    fileprivate func simulateAgent(_ writableBranch: String?, scope: String? = nil) {
        local = nil
        r2 = nil
        r2Traffic = nil
        access = Access(branch: writableBranch, subtree: scope, fork: false, max_upload: 1048576)
    }

    fileprivate func simulateDrive(pending: Int) {
        let url = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)
            .appendingPathComponent("Fake drive/Files", isDirectory: true)
        mounted = url
        drive = DriveStatus(path: url.path, ref: branch, commit: pin, writable: true, pending: pending,
                            conflicts: 0, retrying: false, busy: false, ejecting: nil, draining: nil,
                            received: 0, favorite: "clear")
    }

    fileprivate func simulateSync(_ phase: OfflineStatus.Phase?, skipped: Int = 2) {
        guard let phase else { offline = nil; return }
        let copy = OfflineSelection(branch: branch, subtree: folder, commit: pin, fileLimit: 32 << 20)
        let status = OfflineStatus(key: pin, commit: pin, phase: phase, skipped: skipped, conflicts: 0,
                                   deferredConflicts: phase == .ready ? min(1, skipped) : 0,
                                   deletesHere: phase == .review ? 2 : nil, deletesThere: phase == .review ? 1 : nil,
                                   reviewKey: phase == .review ? pin : nil,
                                   sampleHere: phase == .review ? ["cut-v2.xml", "Posters/storyboard.png"] : nil,
                                   sampleThere: phase == .review ? ["export-notes.txt"] : nil)
        offline = OfflineCopy(selection: copy, status: status, resume: !status.paused)
    }

    // Exercise the same decoder as the status pipe, including missing fields.
    fileprivate func receiveStatus(_ phase: String, busy: Int? = nil, skipped: Int = 0) throws {
        guard var copy = offline else { throw AstraError("Expected a working folder.") }
        var message: [String: Any] = ["phase": phase, "key": pin, "commit": pin,
                                     "conflicts": 0, "skipped": skipped, "deferredConflicts": 0]
        if let busy { message["busyCount"] = busy }
        let data = try JSONSerialization.data(withJSONObject: message)
        copy.status = try OfflineStatus.parse(data, key: copy.status.key)
        offline = copy
    }

    fileprivate func advanceBranch() {
        tree = FileTree(commit: String(repeating: "c", count: 64), entries: entries)
        navigate()
    }
}

extension OfflineFolderForm {
    @MainActor fileprivate init(editing model: Workspace) {
        self.init(model: model)
        _editing = State(initialValue: model.offline)
        _limit = State(initialValue: model.offline!.selection.fileLimit)
        _resume = State(initialValue: model.offline!.resume)
    }

    @MainActor fileprivate init(sample model: Workspace, limit: Int64) {
        self.init(model: model)
        _limit = State(initialValue: limit)
    }
}

extension FolderTransferForm {
    fileprivate func checkRestoreTarget() {
        precondition(path == folderName && selectedRevision == pin && model.tree?.commit != pin)
    }

    fileprivate func checkAction(_ expected: String, enabled: Bool) {
        precondition(command == expected && canSubmit == enabled, expected)
    }

    @MainActor fileprivate init(sample model: Workspace, phase: String) {
        self.init(model: model, restoring: phase == "restore")
        _local = State(initialValue: URL(fileURLWithPath: "/Example/" + folderName, isDirectory: true))
        _path = State(initialValue: folderName)
        func receipt(_ action: String) -> FolderReceipt {
            FolderReceipt(action: action, path: folderName, manifest: String(repeating: "b", count: 64),
                          base: action == "plan" ? pin : nil, commit: action == "plan" ? nil : pin,
                          files: 1, directories: 1, links: 0, bytes: 19205)
        }
        if phase == "blocked" {
            _issue = State(initialValue: "A hard link has another name outside this folder. Choose a self-contained folder or make an independent copy of the reviewed files.")
        } else if !restoring {
            _plan = State(initialValue: receipt("plan"))
        }
        if phase == "retry" {
            _published = State(initialValue: receipt("import"))
            _issue = State(initialValue: "The folder and the selected revision differ. Keep your local copy.")
        }
        if phase == "verify" || phase == "restore" { _complete = State(initialValue: receipt(phase)) }
    }
}

@main
@MainActor
struct DesktopPresentationChecks {
    static let sampleTraffic = R2Traffic(received_bytes: 904295, pack_bytes: 900000, metadata_bytes: 4295,
                                         get_requests: 125, range_requests: 17, cache_hits: 85)

    static func render<V: View>(_ view: V, _ name: String) throws {
        let host = NSHostingView(rootView: view.background(Color.white).environment(\.colorScheme, .light))
        let frame = NSRect(origin: .zero, size: host.fittingSize).integral
        precondition((100...940).contains(frame.width) && (50...610).contains(frame.height), name)
        let window = NSWindow(contentRect: frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = host
        host.frame = frame
        host.layoutSubtreeIfNeeded()
        host.displayIfNeeded()
        guard let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: Int(frame.width) * 2, pixelsHigh: Int(frame.height) * 2,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0) else { throw CocoaError(.coderInvalidValue) }
        bitmap.size = frame.size
        host.cacheDisplay(in: host.bounds, to: bitmap)
        precondition(!window.isVisible)
        guard let data = bitmap.representation(using: .png, properties: [:]) else { throw CocoaError(.coderInvalidValue) }
        let output = URL(fileURLWithPath: ProcessInfo.processInfo.environment["ASTRA_PRESENTATION_DIR"]!, isDirectory: true)
        try data.write(to: output.appendingPathComponent(name + ".png"), options: .withoutOverwriting)
        print(name, frame.size)
    }

    static func checkWorkingFolder(_ profile: R2Location) async throws {
        let model = Workspace()
        try model.populate(profile)
        let delegate = AstraDelegate()
        delegate.workspace = model
        var reopened = 0
        delegate.showWorkspace = { reopened += 1 }

        // Host the menu content without inserting a status item or invoking a command.
        func menu(_ name: String) throws {
            try render(VStack(alignment: .leading) { WorkingFolderMenu(model: model) }
                .padding(16).frame(width: 300), name)
        }
        model.sheet = .offline
        for (limit, deferred) in [(Int64(1 << 30), 1), (0, 0)] {
            let selection = OfflineSelection(branch: model.branch, subtree: "", commit: pin, fileLimit: limit)
            let plan = selection.estimate(model.tree!)
            precondition(plan.deferred == deferred && plan.files + deferred == 5)
            precondition(plan.bytes == (deferred == 1 ? 50_629_228 : 2_200_922_569))
            try render(OfflineFolderForm(sample: model, limit: limit), limit == 0 ? "sync-unlimited" : "sync-1gib")
        }

        let earlier = model.sheetID
        model.sheet = nil
        model.navigate(folderName)
        model.sheet = .offline
        let target = model.setupFolder!
        precondition(!model.closeFolderSheet(earlier) && model.sheet == .offline)
        precondition(model.matchesSetup(target))
        model.advanceBranch()
        precondition(model.setupFolder == target && !model.matchesSetup(target))
        try render(OfflineFolderForm(model: model), "sync-stale-setup")
        let invalidated = model.sheetID
        model.sheet = .endpoint
        precondition(!model.closeFolderSheet(invalidated) && model.sheet == .endpoint)
        model.sheet = nil

        model.simulateAgent(nil)
        precondition(!model.canUpload && !model.canSyncFolder)
        try render(Desktop(model: model).frame(width: 940, height: 610), "sync-readonly")
        model.simulateAgent("other")
        precondition(!model.canSync(folderName))
        model.simulateAgent(model.branch, scope: folderName)
        precondition(!model.canSyncFolder && !model.canSync(folderName + "-old"))
        precondition(model.canSync(folderName) && model.canSync(folderName + "/child"))
        model.sheet = .offline
        precondition(model.setupFolder == nil)
        try render(OfflineFolderForm(model: model), "sync-outside-scope")
        model.sheet = nil
        model.navigate(folderName)
        precondition(model.canSyncFolder)
        model.sheet = .offline
        try render(OfflineFolderForm(model: model), "sync-in-scope")
        model.sheet = nil

        model.navigate()
        model.simulateAgent(model.branch)
        let identity = model.api!.origin.url.absoluteString
        model.simulateSync(.starting, skipped: 0)
        precondition(model.resumePending)
        try render(OfflineFolderForm(model: model), "sync-pending")
        try model.receiveStatus("syncing")
        try menu("sync-menu-first-pass")
        precondition(!delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
        precondition(!delegate.applicationShouldHandleReopen(NSApp, hasVisibleWindows: false))
        precondition(reopened == 1 && model.resumePending && SavedWorkingFolder.read(identity) == nil)

        try model.receiveStatus("retrying", busy: 1)
        let waiting = model.offline!.status
        precondition(waiting.title == "Waiting for open files" && waiting.busyCount == 1)
        precondition(!waiting.paused && waiting.skipped == 0 && model.resumePending)
        precondition(!delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
        try menu("sync-menu-open-file")
        try render(OfflineFolderForm(model: model), "sync-open-file")
        let invalid: [(String, Int?)] = [("retrying", 0), ("retrying", -1), ("ready", 1),
                                         ("unknown", nil), ("review", nil)]
        for (phase, count) in invalid {
            precondition((try? model.receiveStatus(phase, busy: count)) == nil)
        }
        precondition(model.offline?.status == waiting)
        try model.receiveStatus("retrying")
        precondition(model.offline?.status.busyCount == nil && model.offline?.status.title != waiting.title)
        try model.receiveStatus("ready")
        let complete = model.offline!.status
        precondition(complete.icon == "checkmark.circle" && complete.deferredDownloads == nil)
        precondition(complete.title == "Eligible files up to date" && complete.sidebarTitle == "Eligible files synced")
        try model.receiveStatus("ready", skipped: 1)
        let limited = model.offline!.status
        precondition(limited.deferredDownloads == "1 download deferred" && limited.sidebarTitle == "1 over limit")
        precondition(limited.title == "Eligible files synced with limits")
        precondition(!limited.attention && limited.icon == "info.circle")
        try menu("sync-menu-deferred")
        try model.receiveStatus("retrying", busy: 1, skipped: 2)
        precondition(model.offline?.status.sidebarTitle == waiting.title)
        precondition(model.offline?.status.deferredDownloads == "2 downloads deferred")
        model.simulateSync(.ready)
        precondition(model.offline?.status.sidebarTitle == "Unsent edits")
        precondition(model.offline?.status.icon == "exclamationmark.triangle")
        try menu("sync-menu-active")
        SavedWorkingFolder(key: pin, branch: model.branch, subtree: "", fileLimit: 32 << 20).save(identity)
        precondition(SavedWorkingFolder.read(identity)?.key == pin && !model.resumePending)
        let active = model.offline!
        model.navigate(folderName)
        model.sheet = .offline
        precondition(model.setupFolder == nil)
        let opening = model.sheetID
        model.beginFolderSettings()
        precondition(!model.closeFolderSheet(opening) && model.sheet == .offline)
        try render(OfflineFolderForm(editing: model), "sync-settings")
        model.sheet = nil
        precondition(model.offline == active && SavedWorkingFolder.read(identity)?.key == pin)
        model.sheet = .offline
        let paused = await model.pauseOffline()
        precondition(paused && SavedWorkingFolder.read(identity) == nil && model.offline == nil)
        precondition(model.sheet == nil && model.setupFolder == nil)

        // A paused working copy can belong to an older revision than the browser.
        model.advanceBranch()
        model.navigate(folderName)
        let phases: [OfflineStatus.Phase] = [.blocked, .moved, .space, .changed, .review]
        for phase in phases {
            model.simulateSync(phase, skipped: 0)
            precondition(model.offline?.status.commit != model.tree?.commit)
            precondition(model.offline?.status.paused == true && model.offline?.status.attention == true)
            precondition(!delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
            precondition(!delegate.applicationShouldHandleReopen(NSApp, hasVisibleWindows: false))
            if phase == .blocked {
                try render(Desktop(model: model).frame(width: 940, height: 610), "sync-paused")
            }
            if phase == .moved { try render(OfflineFolderForm(model: model), "sync-moved") }
        }
        precondition(reopened == 1 + phases.count)
        try menu("sync-menu-review")
        model.sheet = .offline
        try menu("sync-menu-review-sheet")
        let stopped = await model.pauseOffline()
        precondition(stopped && model.offline == nil && delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
    }

    static func checkMeters() throws {
        let missing = R2ReadSummary(bytes: nil) {}
        let single = R2ReadSummary(bytes: 1) {}
        let full = R2ReadSummary(bytes: sampleTraffic.received_bytes) {}
        precondition(missing.value == "Unavailable" && single.value == "1 byte")
        precondition(full.value == "\(sampleTraffic.received_bytes.formatted()) bytes")
        try render(VStack(spacing: 14) {
            missing
            single
            full
            R2ReadSummary(bytes: .max) {}
        }.padding(16).frame(width: 184), "r2-sidebar")
        var traffic = VideoTraffic()
        for _ in 0..<2 {
            traffic.request(0..<131072)
            traffic.receive(131072)
            traffic.verify(0..<131072)
        }
        let reading = VideoHistory().reading(URL(fileURLWithPath: "/Example/footage.mp4"), traffic)
        precondition(reading.repeated == reading.selected.unique && reading.received == 262144)
        try render(VStack(spacing: 20) {
            VideoMeter(usage: reading, size: 2150293341, local: false, r2: true, quality: nil)
            R2TransferMeter(counters: sampleTraffic)
        }.padding(22).frame(width: 450), "meters")

        let original = URL(fileURLWithPath: "/Example/footage.mp4")
        let preview = URL(fileURLWithPath: "/Example/proxy.mp4")
        let span: Int64 = 1 << 20, size: Int64 = (8 << 30) + 1
        var history = VideoHistory()
        traffic = VideoTraffic()
        func fetch(_ range: Range<Int64>) {
            traffic.request(range)
            traffic.receive(range.count)
            traffic.verify(range)
        }
        func meter() -> VideoMeter {
            VideoMeter(usage: history.reading(original, traffic), size: size,
                       local: false, r2: true, quality: "Original")
        }

        // Reproduce a 71.5 MB movie with 77.45% read. Playback state is independent.
        let clipSize: Int64 = 71_500_000
        let read = clipSize * 7745 / 10_000
        for start in stride(from: Int64(0), to: read, by: Int(span)) {
            fetch(start..<min(start + span, read))
        }
        let clip = VideoMeter(usage: history.reading(original, traffic), size: clipSize,
                              local: true, r2: false, quality: nil)
        precondition(clip.readSummary == "\(fileBytes(read)) read from this file")
        precondition(clip.transfers == "Player received \(fileBytes(read)) locally")
        traffic = VideoTraffic()

        // Seek near EOF, then overlap half the first range. No media allocation.
        precondition(meter().readSummary == "0 B read from the original")
        let end = size - 1
        fetch((end - span)..<end)
        fetch((end - span / 2)..<size)
        let seek = meter()
        precondition(seek.usage.selected.unique == span + 1 && seek.usage.repeated == span / 2)
        precondition(seek.readSummary == "\(fileBytes(span + 1)) read from the original")
        precondition(!seek.transfers.contains("across qualities"))
        precondition(seek.transfers.contains("\(fileBytes(span / 2)) in repeat reads"))

        // Cover all but one byte. Both sizes round to the same GB label, and
        // cumulative delivery already exceeds file size before full coverage.
        for start in stride(from: Int64(1), to: end - span, by: Int(span)) {
            fetch(start..<min(start + span, end - span))
        }
        let almost = meter()
        precondition(almost.usage.received > size && almost.usage.selected.unique == size - 1)
        precondition(almost.readSummary == "\(fileBytes(size - 1)) read from the original")
        fetch(0..<1)
        precondition(meter().usage.selected.unique == size && meter().usage.repeated == span / 2)
        history.finish(original, traffic)
        traffic = VideoTraffic()
        fetch(0..<span)
        traffic.request(span..<(2 * span))
        traffic.receive(4096)
        let switched = VideoMeter(usage: history.reading(preview, traffic), size: 2 * span,
                                  local: false, r2: true, quality: "Preview")
        precondition(switched.readSummary == "\(fileBytes(span)) read from the preview")
        precondition(switched.usage.selected.unique == span)
        precondition(switched.usage.otherUnique == size && switched.usage.repeated == span / 2)
        precondition(switched.usage.received == size + span + span / 2 + 4096)
        precondition(switched.usage.unverified == 4096 && switched.transfers.contains("across qualities"))
        try render(VStack(spacing: 20) {
            clip
            seek
            almost
            switched
        }.padding(22).frame(width: 405), "meter-seeks")
    }

    static func main() async throws {
        precondition(Bundle.main.bundleIdentifier == "dev.astrafs.synthetic.presentation")
        NSApplication.shared.setActivationPolicy(.prohibited)
        precondition(Companion.r2 != nil && Companion.finder != nil && Companion.workspace != nil)
        for symbol in ["folder.badge.plus", "arrow.down.circle", "externaldrive", "sidebar.left",
                       "person.badge.key.fill", "person.crop.circle.badge.checkmark"] {
            precondition(NSImage(systemSymbolName: symbol, accessibilityDescription: nil) != nil, symbol)
        }
        let profile = try R2Location(address: String(repeating: "0", count: 32), bucket: "studio-samples", prefix: "astra")
        precondition(Array(CommandLine.arguments.dropFirst()) == ["--open-r2", profile.id, "--mount"])
        try SavedR2().update(profile, keep: true)
        try await AccountSignInChecks.run()
        let model = Workspace()
        precondition(!model.connected && model.savedR2 == [profile] && !model.canCopyFolder)
        func desktop(_ name: String) throws {
            try render(Desktop(model: model).frame(width: 940, height: 610), name)
        }
        try desktop("saved")
        try model.populate(profile, empty: true)
        try desktop("empty")
        try model.populate(profile)
        precondition(model.connected && model.canOpenDrive && model.canCopyFolder && model.restorePath == nil)
        try desktop("workspace")
        try render(FinderDriveForm(model: model), "drive")
        let delegate = AstraDelegate()
        delegate.workspace = model
        var reopened = 0
        delegate.showWorkspace = { reopened += 1 }
        precondition(delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
        model.sheet = .offline
        try render(OfflineFolderForm(model: model), "work-locally")
        model.sheet = nil
        model.simulateSync(.ready)
        precondition(!delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
        precondition(!delegate.applicationShouldHandleReopen(NSApp, hasVisibleWindows: false))
        precondition(reopened == 1 && model.offline?.status.attention == true)
        precondition(delegate.applicationShouldHandleReopen(NSApp, hasVisibleWindows: true))
        precondition(reopened == 1)
        try desktop("working-folder")
        try render(OfflineFolderForm(model: model), "sync-limits")
        model.simulateSync(.review)
        try render(OfflineFolderForm(model: model), "sync-review")
        model.simulateSync(nil)
        precondition(delegate.applicationShouldTerminateAfterLastWindowClosed(NSApp))
        try render(FolderTransferForm(model: model, restoring: false), "copy")
        try render(FolderCopyDetails(), "copy-details")
        for (phase, action) in [("plan", "Copy and Verify"), ("blocked", "Review Again"),
                                ("retry", "Retry Verification")] {
            let form = FolderTransferForm(sample: model, phase: phase)
            form.checkAction(action, enabled: true)
            try render(form, phase)
        }
        try render(FolderTransferForm(sample: model, phase: "verify"), "verify")
        let folder = model.visible.first!
        precondition(folder.isFolder && model.mountedItem(folder) == nil)
        model.open(folder)
        precondition(model.restorePath == folderName && Summary(model: model).files.map(\.name) == ["package.js"])
        try desktop("folder")
        let restore = FolderTransferForm(model: model, restoring: true)
        try render(restore, "restore")
        try render(FolderTransferForm(sample: model, phase: "restore"), "restored")
        model.advanceBranch()
        restore.checkRestoreTarget()
        try render(restore, "restore-after-change")
        model.simulateDrive(pending: 1)
        precondition(!model.canCopyFolder)
        FolderTransferForm(sample: model, phase: "blocked").checkAction("Review Again", enabled: false)
        FolderTransferForm(sample: model, phase: "retry").checkAction("Retry Verification", enabled: true)
        model.simulateDrive(pending: 0)
        precondition(model.canCopyFolder && model.mountedItem(folder)?.lastPathComponent == folderName)
        try desktop("mounted")
        // A fully synced drive can coexist with a size-limited working folder.
        model.simulateSync(.starting, skipped: 0)
        try model.receiveStatus("ready", skipped: 2)
        precondition(model.driveSummary == "Synced" && model.offline?.status.sidebarTitle == "2 over limit")
        try desktop("sync-and-drive")
        try render(OfflineFolderForm(model: model), "sync-deferred")
        model.simulateSync(nil)
        try await AccountSignInChecks.connectedDrive(model)
        try await checkWorkingFolder(profile)
        try checkMeters()
    }
}
