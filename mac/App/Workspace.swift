import AppKit
import SwiftUI

enum Library: String, CaseIterable, Identifiable {
    case files = "All files", video = "Videos", images = "Images", recent = "Recent"
    var id: String { rawValue }
    var icon: String {
        switch self {
        case .files: "folder"
        case .video: "play.rectangle"
        case .images: "photo.on.rectangle"
        case .recent: "clock"
        }
    }
}

enum Dialog: String, Identifiable {
    case history, fork, endpoint, location, drive, offline, folderCopy, folderRestore
    var id: String { rawValue }
}

struct Transfer: Identifiable {
    let id = UUID()
    let label: String
    var size: Int64
    var bytes: Int64 = 0
    var phase: String
}

@MainActor
final class Workspace: ObservableObject {
    @Published var address: String
    @Published var token = ""
    @Published var remember = false
    @Published var branch = "main"
    @Published private(set) var branches: [String] = []
    @Published private(set) var access: Access?
    @Published private(set) var api: WorkspaceAPI?
    @Published private(set) var tree: FileTree?
    @Published private(set) var changes: [Revision] = []
    @Published private(set) var isPast = false
    @Published var selection: String? {
        didSet { if selection != oldValue { landing = nil } }
    }
    @Published var pendingLink = ""
    @Published private(set) var landing: SnapshotLink?
    @Published private(set) var openID = UUID()
    @Published var library: Library = .files
    @Published var folder = ""
    @Published var search = "" {
        didSet { if search != oldValue { selection = nil } }
    }
    @Published var error: String?
    // An old helper completion must not act on a second presentation of the same sheet.
    private(set) var sheetID = UUID()
    private(set) var setupFolder: OfflineSelection?
    private var deferredResume = false
    @Published var sheet: Dialog? {
        didSet {
            guard oldValue != sheet else { return }
            sheetID = UUID()
            setupFolder = nil
            if sheet == .offline, offline == nil, let tree, canSyncFolder {
                setupFolder = OfflineSelection(branch: branch, subtree: folder, commit: tree.commit, fileLimit: 32 << 20)
            }
            if deferredResume, oldValue == .endpoint {
                deferredResume = false
                if sheet == nil { Task { await resumeWorkingFolder() } }
            }
        }
    }
    @Published var busy: String?
    @Published var transfer: Transfer?
    @Published var mounted: URL?
    @Published private(set) var drive: DriveStatus?
    @Published private(set) var offline: OfflineCopy?
    @Published private(set) var autoMountLocal: Bool
    @Published var notice: String?
    private var job: Task<Void, Never>?
    private var local: Companion?
    @Published private(set) var r2: R2Location?
    @Published private(set) var savedR2 = SavedR2().all
    @Published private(set) var r2Traffic: R2Traffic?
    private var r2Monitor: Task<Void, Never>?
    private var r2Secret: R2Secret?
    var personal: Bool { local != nil }
    var automaticDrive: Bool {
        guard let r2 else { return autoMountLocal }
        return UserDefaults.standard.string(forKey: "mountR2Drive") == r2.id
    }
    var folderClient: FolderClient? {
        guard let python = local?.python, let resources = Companion.workspace else { return nil }
        return FolderClient(python: python, workspace: resources.deletingLastPathComponent(),
                            home: r2?.home ?? Companion.home, profile: r2, secret: r2Secret)
    }
    var canCopyFolder: Bool { personal && canSyncFolder && (drive?.pending ?? 0) == 0 && !driveClosing }
    var restorePath: String? {
        guard personal, connected, library == .files else { return nil }
        if let selected, selected.isFolder { return selected.path }
        return folder.isEmpty ? nil : folder
    }

    private var volume: (any DriveConnection)?
    private let shortcutVerifier = DriveShortcutVerifier()
    @Published private(set) var ejectRequested = false
    @Published private(set) var driveRecovery: DriveExit?
    var uncertainDrive: Bool { driveRecovery == .unknown }
    var driveClosing: Bool { ejectRequested || drive?.disconnecting == true }
    var canOpenDrive: Bool { !uncertainDrive && !driveClosing }
    var driveSummary: String {
        if drive?.disconnecting == true { return drive?.summary ?? "Ejecting…" }
        if ejectRequested { return "Eject requested…" }
        if uncertainDrive { return "Check drive" }
        if driveRecovery == .pending { return "Check saves" }
        return drive?.summary ?? "Finder drive…"
    }

    func dismissSaveReminder() {
        if driveRecovery == .pending { driveRecovery = nil }
    }
    private var copier: Companion?
    private var folderWatch: WorkingFolderWatch?
    private var copyMonitor: Task<Void, Never>?
    private var driveMonitor: Task<Void, Never>?
    private var treeRefresh: Task<Void, Never>?
    private var noticeJob: Task<Void, Never>?
    private var handledLaunch = false

    // An explicit app launch may select one previously saved workspace. No
    // credentials, endpoints or mount paths are accepted from process arguments.
    func openRequestedDrive() async {
        guard !handledLaunch else { return }
        handledLaunch = true
        let args = Array(CommandLine.arguments.dropFirst())
        guard args.first == "--open-r2" else { return }
        guard (args.count == 2 || (args.count == 3 && args.last == "--mount")),
              let profile = savedR2.first(where: { $0.id == args[1] }) else {
            error = "Choose the ID of a saved Cloudflare R2 workspace."
            return
        }
        guard !connected, !locked, sheet == nil, pendingLink.isEmpty else { return }
        await connectR2(profile, skipMount: true)
        if r2 == profile, args.count == 3, !Task.isCancelled && error == nil {
            await showInFinder(automatic: true)
        }
    }

    init() {
        address = SavedGateways().all.first ?? ""
        autoMountLocal = UserDefaults.standard.bool(forKey: "mountLocalDrive")
    }

    #if ASTRA_DRIVE_LIFECYCLE_TEST
    init(testDrive: any DriveConnection) {
        address = ""
        autoMountLocal = false
        volume = testDrive
    }
    #endif

    var savedAddresses: [String] { SavedGateways().all }
    var hasKey: Bool { SavedGateways().contains(address) }
    var localMode: Bool { personal && r2 == nil }
    var connected: Bool { api != nil && tree != nil }
    var locked: Bool { busy != nil || transfer != nil }
    var title: String { r2?.bucket ?? (localMode ? "On My Mac" : api?.origin.url.host ?? "Workspace") }
    var revision: String { String((tree?.commit ?? "").prefix(10)) }
    var selected: RemoteFile? { tree?.entries.first { $0.path == selection } }
    private var writableBranch: Bool { !isPast && access?.writable(branch) == true }
    var canUpload: Bool { writableBranch && library == .files }
    var canSyncFolder: Bool { canSync(folder) }

    func canSync(_ path: String) -> Bool {
        library == .files && canSyncInBackground(path)
    }

    // The selected library controls new setups, never the grant on a bound copy.
    private func canSyncInBackground(_ path: String) -> Bool {
        guard connected, writableBranch, !locked, !driveClosing else { return false }
        if let scope = access?.subtree, !scope.isEmpty {
            return path.utf8.elementsEqual(scope.utf8) || path.utf8.starts(with: (scope + "/").utf8)
        }
        return true
    }

    private var workingIdentity: String? {
        if let r2 { return "r2/" + r2.id }
        return localMode ? "local" : api?.origin.url.absoluteString
    }

    var resumePending: Bool {
        guard let copy = offline, copy.resume, !copy.status.paused, ![.ready, .stopping].contains(copy.status.phase),
              let identity = workingIdentity else { return false }
        return SavedWorkingFolder.read(identity)?.key != copy.status.key
    }

    private func resumeWorkingFolder() async {
        guard pendingLink.isEmpty, error == nil, offline == nil,
              let identity = workingIdentity, let choice = SavedWorkingFolder.read(identity),
              let tree, choice.branch == branch, canSyncInBackground(choice.subtree) else { return }
        if sheet == .endpoint { deferredResume = true; return }
        guard sheet == nil else { return }
        let selection = OfflineSelection(branch: branch, subtree: choice.subtree, commit: tree.commit,
                                         fileLimit: choice.fileLimit)
        await startOffline(selection, resume: true, resumeKey: choice.key)
    }
    var entries: [RemoteFile] { tree?.entries ?? [] }
    var visible: [RemoteFile] {
        let term = search.trimmingCharacters(in: .whitespaces)
        let filtered = entries.filter { item in
            if !term.isEmpty && !item.name.localizedCaseInsensitiveContains(term) { return false }
            switch library {
            case .files:
                return term.isEmpty ? item.parent == folder : (folder.isEmpty || item.path.hasPrefix(folder + "/"))
            case .video: return item.isVideo && !item.isVideoCompanion
            case .images: return item.isImage
            case .recent: return item.isFile && !item.isVideoCompanion
            }
        }
        if library == .recent { return Array(filtered.sorted { $0.mtime > $1.mtime }.prefix(50)) }
        return filtered.sorted {
            if $0.isFolder != $1.isFolder { return $0.isFolder }
            return $0.name.localizedStandardCompare($1.name) == .orderedAscending
        }
    }

    func notify(_ text: String) {
        noticeJob?.cancel()
        notice = text
        noticeJob = Task {
            try? await Task.sleep(for: .seconds(3))
            if !Task.isCancelled { notice = nil }
        }
    }

    func report(_ problem: Error) {
        // An aborted branch switch must preserve the drive's recovery message.
        guard !Task.isCancelled, !(problem is CancellationError) else { return }
        if let network = problem as? URLError {
            if network.code == .cancelled { return }
            error = "Cannot reach the workspace. \(network.localizedDescription)"
        } else if problem is DecodingError {
            error = "The server returned invalid workspace metadata."
        } else {
            error = problem.localizedDescription
        }
    }

    func chooseToken() {
        let panel = NSOpenPanel()
        panel.title = "Select a private Astra token"
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url {
            do { token = try Credentials.read(url) } catch { report(error) }
        }
    }

    func connect(localMode: Bool = false, useKeychain: Bool = false, skipMount: Bool = false) async {
        guard !locked, !connected else { return }
        busy = localMode ? "Opening local workspace…" : "Connecting…"
        defer {
            busy = nil
            if connected && !pendingLink.isEmpty { sheet = .location }
        }
        do {
            let source: SessionOrigin
            let helper: Companion?
            if localMode {
                let child = Companion(local: true)
                helper = child
                source = try await child.openLocal()
            } else {
                helper = nil
                let password = try useKeychain ? Credentials.load(address) : token
                source = try SessionOrigin(address: address, token: password)
            }
            let client = WorkspaceAPI(origin: source)
            let startingBranch = localMode ? "main" : branch
            try await load(client, ref: startingBranch, newBranch: startingBranch)
            local = helper
            api = client
            if localMode && autoMountLocal && !skipMount && !uncertainDrive && Companion.finder != nil {
                await reconnectDrive()
            }
            if !localMode {
                address = source.url.absoluteString
                if remember && !useKeychain {
                    // A forwarded localhost port may serve an unrelated process tomorrow.
                    guard source.url.scheme?.lowercased() == "https" else {
                        token = ""
                        remember = false
                        notify("Connected for this session. HTTP tokens stay in memory.")
                        return
                    }
                    try Credentials.save(source)
                }
                if remember || useKeychain { SavedGateways().update(address, keep: true) }
            }
            token = ""
            remember = false
            busy = nil
            await resumeWorkingFolder()
        } catch {
            if connected { token = "" }
            report(error)
        }
    }

    func connectR2(_ profile: R2Location, secret: R2Secret? = nil, rememberKey: Bool = false,
                   initialize: Bool = false, skipMount: Bool = false) async {
        guard !locked, !connected else { return }
        busy = initialize ? "Creating an R2 workspace…" : "Opening R2…"
        defer {
            busy = nil
            if connected && !pendingLink.isEmpty { sheet = .location }
        }
        do {
            let key = try secret ?? R2Keychain.load(profile)
            let child = Companion(local: true)
            let source = try await child.openR2(profile, secret: key, initialize: initialize)
            let client = WorkspaceAPI(origin: source)
            try await load(client, ref: "main", newBranch: "main")
            local = child
            r2 = profile
            r2Secret = key
            let updates = child.messages { try? JSONDecoder().decode(R2Traffic.self, from: $0) }
            r2Monitor = Task { [weak self, weak child] in
                for await totals in updates {
                    guard let self, let child, self.local === child, !Task.isCancelled else { return }
                    self.r2Traffic = totals
                }
                if let child, self?.local === child { self?.r2Traffic = nil }
            }
            api = client
            token = ""
            remember = false
            if rememberKey || secret == nil {
                if secret != nil { try R2Keychain.save(key, for: profile) }
                try SavedR2().update(profile, keep: true)
                savedR2 = SavedR2().all
            }
            if automaticDrive && !skipMount && !uncertainDrive && Companion.finder != nil {
                await reconnectDrive()
            }
            busy = nil
            await resumeWorkingFolder()
        } catch { report(error) }
    }

    func forgetR2(_ profile: R2Location) {
        guard !locked, !connected else { return }
        do {
            try R2Keychain.remove(profile)
            SavedWorkingFolder.clear("r2/" + profile.id)
            try SavedR2().update(profile, keep: false)
            savedR2 = SavedR2().all
            if UserDefaults.standard.string(forKey: "mountR2Drive") == profile.id {
                UserDefaults.standard.removeObject(forKey: "mountR2Drive")
            }
        } catch { report(error) }
    }

    @discardableResult
    func disconnect() async -> Bool {
        guard !locked else { return false }
        if !(await unmount()) { return false }
        busy = "Closing workspace…"
        defer { busy = nil }
        if !(await finishOffline()) { return false }
        job?.cancel()
        job = nil
        transfer = nil
        r2Monitor?.cancel()
        r2Monitor = nil
        r2Traffic = nil
        local?.stop()
        local = nil
        r2Secret = nil
        r2 = nil
        tree = nil
        api = nil
        access = nil
        branches = []
        changes = []
        branch = "main"
        isPast = false
        token = ""
        sheet = nil
        pendingLink = ""
        landing = nil
        notice = nil
        navigate()
        return true
    }

    func forget() {
        do {
            let origin = try SessionOrigin.validated(address)
            try Credentials.remove(origin)
            SavedWorkingFolder.clear(origin.absoluteString)
            SavedGateways().update(address, keep: false)
            address = ""
            token = ""
        } catch { report(error) }
    }

    func navigate(_ location: String = "", section: Library = .files) {
        folder = location
        library = section
        search = ""
        selection = nil
    }

    func open(_ file: RemoteFile) {
        if file.isFolder { navigate(file.path) } else { selection = file.path }
    }

    private func load(_ client: WorkspaceAPI, ref: String, newBranch: String?, keepFolder: Bool = false,
                      target: SnapshotLink? = nil) async throws {
        async let fresh = client.tree(ref)
        async let names = client.branches()
        async let policy = client.access()
        let (snapshot, listed, permissions) = try await (fresh, names, policy)
        guard !Task.isCancelled else { throw CancellationError() }
        if let target {
            guard snapshot.commit == target.commit,
                  snapshot.entries.contains(where: { $0.isFile && $0.path.utf8.elementsEqual(target.path.utf8) })
            else { throw AstraError("This version does not contain the linked file.") }
        }
        landing = nil
        // The live volume follows its branch. Advancing that branch must not
        // invalidate open files or replace the user's Finder sidebar location.
        let follow = volume != nil && drive?.ref != ref
        if follow {
            guard await ejectDrive() else { throw CancellationError() }
        }
        if let copy = offline, copy.selection.branch != ref {
            let pending = resumePending
            guard await finishOffline() else { throw CancellationError() }
            if pending { notify("The first sync hadn’t finished. Choose Work locally again when you return.") }
        }
        tree = snapshot
        branches = listed
        access = permissions
        if let newBranch { branch = newBranch }
        isPast = validID(ref)
        if !keepFolder || (!folder.isEmpty && !entries.contains { $0.isFolder && $0.path == folder }) {
            navigate()
        } else if !entries.contains(where: { $0.path == selection }) { selection = nil }
        if follow { await reconnectDrive() }
    }

    func changeBranch(_ name: String? = nil, commit: String? = nil) async {
        guard let api, !locked else { return }
        busy = "Loading snapshot…"
        defer { busy = nil }
        do {
            try await load(api, ref: commit ?? name ?? branch, newBranch: name, keepFolder: name == nil)
            busy = nil
            await resumeWorkingFolder()
        } catch { report(error) }
    }

    func history() async {
        guard let api, !locked else { return }
        busy = "Loading history…"
        defer { busy = nil }
        do {
            changes = try await api.history(branch)
            sheet = .history
        } catch { report(error) }
    }

    func fork(_ name: String) async {
        guard let api, let tree, !locked else { return }
        busy = "Creating branch…"
        defer { busy = nil }
        do {
            try await api.fork(commit: tree.commit, name: name)
            try await load(api, ref: name, newBranch: name, keepFolder: true)
            notify("Created \(name)")
        } catch { report(error) }
    }

    func attachDrive() async throws -> URL {
        guard !uncertainDrive else { throw AstraError(DriveExit.unknownWarning) }
        guard !driveClosing else { throw AstraError("Wait for the Finder drive to finish ejecting.") }
        guard let api, let tree else { throw CancellationError() }
        if let bridge = volume {
            if let mounted, bridge.driveExit == nil { return mounted }
            guard finishDrive(bridge) else { throw CancellationError() }
        }
        let ref = isPast ? tree.commit : branch
        let bridge = Companion(local: false)
        let (mount, first) = try await bridge.mountDrive(api.origin, ref: ref, personal: personal)
        guard !Task.isCancelled, self.tree?.commit == tree.commit, self.api != nil, volume == nil else {
            bridge.stop()
            throw CancellationError()
        }
        volume = bridge
        mounted = mount
        drive = first
        refreshFromDrive(first)
        driveMonitor = Task { [weak self, weak bridge] in
            guard let bridge else { return }
            for await state in bridge.updates(for: ref) {
                guard let self, self.volume === bridge, !Task.isCancelled else { return }
                if state.conflicts > (self.drive?.conflicts ?? 0) {
                    self.notify("Both edits are safe. Look for a conflict copy in Finder.")
                }
                self.drive = state
                self.refreshFromDrive(state)
            }
        }
        bridge.process.terminationHandler = { [weak self, weak bridge] _ in
            Task { @MainActor in
                if let self, let bridge, self.volume === bridge {
                    self.finishDrive(bridge)
                }
            }
        }
        guard bridge.driveExit == nil else {
            guard finishDrive(bridge) else { throw CancellationError() }
            throw AstraError("The Finder drive disconnected. Try opening it again.")
        }
        return mount
    }

    private func refreshFromDrive(_ state: DriveStatus) {
        if !state.retrying { refreshFromSync(ref: state.ref, commit: state.commit, viaDrive: true) }
    }

    private func refreshFromSync(ref: String, commit: String, viaDrive: Bool) {
        let source: (any DriveConnection)? = viaDrive ? volume : copier
        guard let source, !isPast, ref == branch, let api, commit != tree?.commit else { return }
        treeRefresh?.cancel()
        treeRefresh = Task { [weak self, weak source] in
            guard let self else { return }
            // Another session can have the same branch and commit. Check the
            // originating helper both before the request and after it returns.
            @MainActor func current() -> Bool {
                guard let source, !Task.isCancelled, self.connected, !self.isPast, self.branch == ref else { return false }
                if viaDrive { return self.volume === source && self.drive?.commit == commit }
                return self.copier === source && self.offline?.status.commit == commit &&
                    self.offline?.status.phase != .stopping
            }
            while current(), self.tree?.commit != commit {
                if self.locked {
                    try? await Task.sleep(for: .milliseconds(300))
                    continue
                }
                do {
                    // A normal upload may already have advanced the branch.
                    // Read its current tip instead of restoring an older event.
                    let snapshot = try await api.tree(ref)
                    guard current(), self.tree?.commit != commit else { return }
                    if self.locked { continue }
                    self.tree = snapshot
                    if !self.folder.isEmpty && !self.entries.contains(where: { $0.isFolder && $0.path == self.folder }) {
                        self.navigate()
                    } else if !self.entries.contains(where: { $0.path == self.selection }) {
                        self.selection = nil
                    }
                    return
                } catch {
                    try? await Task.sleep(for: .seconds(2))
                }
            }
        }
    }

    private func reconnectDrive() async {
        do { _ = try await attachDrive() }
        catch is CancellationError { return }
        catch { report(error) }
    }

    func matchesSetup(_ selection: OfflineSelection) -> Bool {
        canSync(selection.subtree) && branch == selection.branch && tree?.commit == selection.commit &&
            folder.utf8.elementsEqual(selection.subtree.utf8)
    }

    func beginFolderSettings() {
        // A delayed first sync must leave the settings editor open.
        sheetID = UUID()
    }

    @discardableResult
    func closeFolderSheet(_ id: UUID) -> Bool {
        guard sheet == .offline, sheetID == id else { return false }
        sheet = nil
        return true
    }

    func startOffline(_ selection: OfflineSelection, resume: Bool = false, resumeKey: String? = nil,
                      approvedDeletes: String? = nil, showInFinder: Bool = false) async {
        let presentation = sheetID
        guard canSyncInBackground(selection.subtree), let api, let identity = workingIdentity,
              copier == nil, offline == nil, branch == selection.branch, tree?.commit == selection.commit,
              resumeKey != nil || matchesSetup(selection) else {
            error = "Open the current writable folder and review its latest version before syncing."
            return
        }
        busy = "Opening local folder…"
        defer { busy = nil }
        let helper = Companion(local: false)
        do {
            let first = try await helper.startOffline(selection, origin: api.origin, personal: personal,
                                                      resumeKey: resumeKey, approvedDeletes: approvedDeletes)
            if resumeKey == nil { SavedWorkingFolder.clear(identity) }
            copier = helper
            setupFolder = nil
            offline = OfflineCopy(selection: selection, status: first, resume: resume)
            copyMonitor = Task { [weak self, weak helper] in
                guard let helper else { return }
                let events = helper.messages { try OfflineStatus.parse($0, key: first.key) }
                var opening = true
                for await state in events {
                    guard let self, self.copier === helper, !Task.isCancelled else { return }
                    if state.deferredConflicts > (self.offline?.status.deferredConflicts ?? 0) {
                        self.notify("Some local edits clash with larger files. Check folder sync.")
                    }
                    if state.conflicts > (self.offline?.status.conflicts ?? 0) {
                        self.notify("Check the conflict copies in your local folder.")
                    }
                    // Disconnect can stop the monitor immediately after the paused state
                    // is published. Revoke auto-resume first, without losing the review choice.
                    if state.paused {
                        SavedWorkingFolder.clear(identity)
                        if state.phase != .review { self.offline?.resume = false }
                    }
                    guard self.offline?.status.phase != .stopping else { continue }
                    self.offline?.status = state
                    if state.phase == .ready {
                        if opening {
                            opening = false
                            if resume {
                                SavedWorkingFolder(key: first.key, branch: selection.branch,
                                                   subtree: selection.subtree, fileLimit: selection.fileLimit)
                                    .save(identity)
                            }
                            if showInFinder && self.closeFolderSheet(presentation) { self.revealOffline() }
                        }
                        if self.folderWatch == nil {
                            self.folderWatch = WorkingFolderWatch(directory: state.directory, helper: helper)
                        }
                    }
                    // An open file can defer one local update despite a successful
                    // branch check. Ordinary network retries carry no new snapshot.
                    if state.phase == .ready || state.busyCount != nil {
                        self.refreshFromSync(ref: selection.branch, commit: state.commit, viaDrive: false)
                    }
                }
                guard let self, self.copier === helper, !Task.isCancelled else { return }
                if self.offline?.status.phase == .stopping {
                    self.offline = nil
                } else if self.offline?.status.paused != true {
                    SavedWorkingFolder.clear(identity)
                    self.offline?.resume = false
                    self.offline?.status.phase = .blocked
                } else if self.offline?.status.phase == .review && self.sheet == nil && self.sheetID == presentation {
                    self.sheet = .offline
                }
                self.folderWatch = nil
                self.copier = nil
                self.copyMonitor = nil
            }
        } catch {
            helper.stop()
            closeFolderSheet(presentation)
            if resumeKey != nil {
                SavedWorkingFolder.clear(identity)
                self.error = "Folder sync stayed paused. Check the original folder and workspace access, then choose Work locally again."
            } else { report(error) }
        }
    }

    enum FolderChange {
        case settings(limit: Int64, resume: Bool)
        case confirmDeletions
    }

    // Refresh before selecting the folder. A browser refresh can otherwise
    // fall back to the root when a peer renames the selected directory.
    func reviewWorkingFolder(_ copy: OfflineCopy, _ change: FolderChange) async {
        let original = copy.selection
        let presentation = sheetID
        guard sheet == .offline, !locked, !isPast, branch == original.branch,
              let current = offline, current.status.key == copy.status.key, current.selection == original,
              let api, let identity = workingIdentity else { return }
        let limit: Int64, resume: Bool, approval: String?
        // A first run can pause before it has a binding. Existing copies and all
        // deletion approvals must reopen the exact bound directory.
        let bound = current.status.phase == .ready || SavedWorkingFolder.read(identity)?.key == current.status.key
        switch change {
        case let .settings(value, enabled):
            guard ![.moved, .review, .stopping].contains(current.status.phase) else { return }
            (limit, resume, approval) = (value, enabled, nil)
        case .confirmDeletions:
            guard copy.status.phase == .review, let review = copy.status.reviewKey, validID(review),
                  current.status.reviewKey == review, current.status.phase == .review else { return }
            (limit, resume, approval) = (original.fileLimit, copy.resume, review)
        }
        busy = "Checking the original folder…"
        defer { busy = nil }
        // Only an explicit Apply or deletion confirmation reaches this point.
        SavedWorkingFolder.clear(identity)
        guard await finishOffline(), sheetID == presentation else { return }
        do {
            try await load(api, ref: original.branch, newBranch: nil, keepFolder: true)
        } catch {
            closeFolderSheet(presentation)
            report(error)
            return
        }
        guard sheetID == presentation, identity == workingIdentity, branch == original.branch else { return }
        let path = original.subtree
        busy = nil
        guard let tree, path.isEmpty || tree.entries.contains(where: {
            $0.isFolder && $0.path.utf8.elementsEqual(path.utf8)
        }) else {
            sheet = nil
            error = "The original folder moved or was removed. Sync is paused. Your local files are still on this Mac."
            return
        }
        navigate(path)
        guard canSync(path) else {
            sheet = nil
            error = "You no longer have write access to the original folder. Sync is paused."
            return
        }
        let selection = OfflineSelection(branch: branch, subtree: path, commit: tree.commit, fileLimit: limit)
        await startOffline(selection, resume: resume, resumeKey: bound || approval != nil ? copy.status.key : nil,
                           approvedDeletes: approval)
    }

    @discardableResult
    func pauseOffline() async -> Bool {
        guard !locked, offline != nil else { return false }
        let presentation = sheetID
        if let identity = workingIdentity { SavedWorkingFolder.clear(identity) }
        busy = "Pausing folder sync…"
        defer { busy = nil }
        guard await finishOffline() else { return false }
        closeFolderSheet(presentation)
        return true
    }

    private func finishOffline() async -> Bool {
        guard let helper = copier else { offline = nil; return true }
        folderWatch = nil
        offline?.status.phase = .stopping
        helper.stop()
        let deadline = ContinuousClock.now + .seconds(15)
        while helper.process.isRunning && ContinuousClock.now < deadline {
            try? await Task.sleep(for: .milliseconds(100))
        }
        guard !helper.process.isRunning else {
            error = "Folder sync is still finishing. Leave Astra FS open until it pauses."
            return false
        }
        copyMonitor?.cancel()
        copyMonitor = nil
        copier = nil
        offline = nil
        return true
    }

    func revealOffline(pin: Bool = false) {
        guard let copy = offline else { return }
        let url = copy.status.directory
        let fd = Darwin.open(url.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY)
        guard fd >= 0 else {
            error = "The local folder moved or is no longer available."
            return
        }
        defer { close(fd) }
        var info = stat()
        var volume = statfs()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(),
              fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else {
            error = "The local folder must stay on this Mac."
            return
        }
        if pin {
            notify("In Finder, press ⌃⌘T to add Astra Offline to Favorites.")
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            NSWorkspace.shared.open(url, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
                guard error != nil else { return }
                Task { @MainActor [weak self] in self?.notify("The local folder could not be opened.") }
            }
        }
    }

    func mountedItem(_ file: RemoteFile) -> URL? {
        guard let mounted, !locked, canOpenDrive, drive != nil,
              (file.isFile || file.isFolder), validPath(file.path), entries.contains(file),
              !file.path.split(separator: "/").contains(where: { $0.hasPrefix("._") || $0 == ".DS_Store" })
        else { return nil }
        return mounted.appendingPathComponent(file.path, isDirectory: file.isFolder)
    }

    func revealMounted(_ file: RemoteFile) {
        guard let url = mountedItem(file) else { return }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    func showInFinder(pin: Bool = false, automatic: Bool? = nil) async {
        guard connected, !locked else { return }
        guard !uncertainDrive else { error = DriveExit.unknown.warning; return }
        if driveClosing {
            notify("Wait for the Finder drive to finish ejecting before reopening it.")
            return
        }
        busy = pin ? "Preparing Finder shortcut…" : "Opening Finder…"
        defer { busy = nil }
        do {
            let mount: URL
            if pin {
                if let mounted {
                    mount = mounted.deletingLastPathComponent()
                } else {
                    mount = try await Companion(local: false).prepareSidebar(native: true)
                }
            } else {
                mount = try await attachDrive()
            }
            if let r2, let automatic {
                let defaults = UserDefaults.standard
                if automatic && savedR2.contains(r2) {
                    defaults.set(r2.id, forKey: "mountR2Drive")
                } else if defaults.string(forKey: "mountR2Drive") == r2.id {
                    defaults.removeObject(forKey: "mountR2Drive")
                }
            } else if localMode, let automatic {
                autoMountLocal = automatic
                UserDefaults.standard.set(automatic, forKey: "mountLocalDrive")
                if automatic { UserDefaults.standard.removeObject(forKey: "mountR2Drive") }
            }
            if pin {
                notify("In Finder, press ⌃⌘T to add Astra FS to Favorites.")
                NSWorkspace.shared.activateFileViewerSelecting([mount])
            } else {
                reveal(mount)
            }
        } catch is CancellationError { return }
        catch { report(error) }
    }

    private func reveal(_ mount: URL) {
        // Never perform synchronous LaunchServices openURL on a network root.
        NSWorkspace.shared.open(mount, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
            guard error != nil else { return }
            Task { @MainActor [weak self] in
                self?.notify("The drive is mounted. Open Astra FS from Finder’s sidebar.")
            }
        }
    }

    func openDocument(_ url: URL) {
        if url.isFileURL && url.pathExtension.lowercased() == "astradrive" {
            guard !uncertainDrive else { error = DriveExit.unknown.warning; return }
            guard !locked, sheet == nil, pendingLink.isEmpty, volume == nil, !driveClosing else {
                notify("Finish the current operation before opening the Finder drive.")
                return
            }
            busy = "Checking Finder shortcut…"
            Task {
                let valid = await shortcutVerifier.verify {
                    Companion.finder != nil && Companion.isDriveShortcut(url)
                }
                busy = nil
                guard !Task.isCancelled, !locked, sheet == nil, pendingLink.isEmpty,
                      volume == nil, canOpenDrive else { return }
                guard valid else {
                    error = "Open the Connect to Astra FS shortcut inside the Astra FS Favorites folder after the drive has finished ejecting."
                    return
                }
                if !connected, let savedID = UserDefaults.standard.string(forKey: "mountR2Drive") {
                    guard let profile = savedR2.first(where: { $0.id == savedID }) else {
                        error = "Choose a saved R2 workspace before reopening this drive."
                        return
                    }
                    await connectR2(profile)
                    if r2 == profile, mounted != nil { await showInFinder() }
                } else if !connected && autoMountLocal && Companion.workspace != nil {
                    await connect(localMode: true)
                    if localMode, mounted != nil { await showInFinder() }
                } else if connected || Companion.workspace != nil {
                    sheet = .drive
                }
            }
            return
        }
        if url.scheme == "astrafs" {
            guard let link = SnapshotLink(url.absoluteString) else {
                error = "This Astra link is invalid."
                return
            }
            guard !locked, sheet == nil else {
                error = "Finish the current operation, then open the link again."
                return
            }
            pendingLink = link.text
            if connected { sheet = .location }
            return
        }
        error = "Open an Astra workspace link or its Finder drive shortcut."
    }

    func visit(_ target: SnapshotLink) async {
        guard let api, !locked else { return }
        busy = "Opening version…"
        defer { busy = nil }
        do {
            try await load(api, ref: target.commit, newBranch: nil, target: target)
            guard let item = entries.first(where: { $0.path.utf8.elementsEqual(target.path.utf8) }) else { return }
            navigate(item.parent)
            open(item)
            landing = target
            openID = UUID()
        } catch { report(error) }
    }

    private func clearDrive() {
        driveMonitor?.cancel()
        driveMonitor = nil
        treeRefresh?.cancel()
        treeRefresh = nil
        drive = nil
        volume = nil
        mounted = nil
        ejectRequested = false
    }

    // Both the termination callback and the eject loop can arrive first.
    // Only clear the matching helper, and report success only on clean exit.
    @discardableResult
    func finishDrive(_ bridge: any DriveConnection) -> Bool {
        guard let outcome = bridge.driveExit else { return false }
        if volume === bridge {
            clearDrive()
            if let warning = outcome.warning {
                driveRecovery = outcome
                error = warning
            }
        }
        return outcome == .clean
    }

    private func ejectDrive() async -> Bool {
        guard let bridge = volume else { return true }
        if ejectRequested && bridge.driveExit == nil {
            error = "The drive is still disconnecting. Leave Astra FS open and close any documents, previews and Finder windows on the drive."
            return false
        }
        // The helper may be blocked before it can send an ejecting status.
        // Keep this intent across timeout or cancellation of the UI task.
        ejectRequested = true
        bridge.stop()
        let deadline = ContinuousClock.now + .seconds(25)
        while bridge.driveExit == nil, ContinuousClock.now < deadline {
            if drive?.ejecting == true { busy = "Waiting for macOS to eject Astra FS…" }
            if drive?.draining == true { busy = drive?.summary }
            if drive?.busy == true {
                error = "Close files on Astra FS. The drive will eject when they’re closed."
                return false
            }
            do { try await Task.sleep(for: .milliseconds(100)) }
            catch { return false }
        }
        guard bridge.driveExit != nil else {
            if drive?.draining == true {
                error = "Astra FS is still finishing saves. Try again in a moment."
            } else {
                error = "The drive is still disconnecting. Close documents, previews and Finder windows on the drive. Leave Astra FS open until ejection finishes."
            }
            return false
        }
        return finishDrive(bridge)
    }

    @discardableResult
    func unmount() async -> Bool {
        guard !locked else { return false }
        busy = "Ejecting Astra FS…"
        defer { busy = nil }
        return await ejectDrive()
    }

    func copyAgent() {
        guard let api, let tree else { return }
        var worker: LocalAgent?
        if let python = local?.python, let resources = Companion.workspace {
            let client = resources.deletingLastPathComponent().appendingPathComponent("scripts/astra.py")
            worker = LocalAgent(home: r2?.home ?? Companion.home, python: python, client: client)
        }
        clipboard(agentCommands(url: api.origin.url, commit: tree.commit, branch: isPast ? nil : branch, local: worker))
        notify(worker == nil ? "Copied setup. Set ASTRA_TOKEN_FILE after pasting." : "Copied local setup")
    }

    func save(_ file: RemoteFile) {
        guard let api, let tree, let size = file.size, !locked else { return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = file.name
        panel.title = "Download the full file (\(fileBytes(size)))"
        panel.message = "Choose a new file name. Astra FS keeps existing files unchanged."
        panel.prompt = "Download"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let start = Transfer(label: file.name, size: size, phase: "Downloading")
        transfer = start
        job = Task { [self] in
            defer { if transfer?.id == start.id { transfer = nil } }
            do {
                try await api.save(file, commit: tree.commit, destination: url) { [weak self] count in
                    Task { @MainActor [weak self] in
                        if self?.transfer?.id == start.id { self?.transfer?.bytes = count }
                    }
                }
                try Task.checkCancellation()
                notify("Saved \(file.name)")
            } catch { report(error) }
        }
    }

    func chooseUpload() {
        guard let api, let tree, let access, canUpload, !locked else { return }
        let panel = NSOpenPanel()
        panel.title = "Upload to \(branch)"
        panel.prompt = "Upload"
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let path = folder.isEmpty ? url.lastPathComponent : folder + "/" + url.lastPathComponent
        if let subtree = access.subtree, path != subtree && !path.hasPrefix(subtree + "/") {
            error = "This token can write only to \(subtree)."
            return
        }
        if entries.contains(where: { $0.path == path }) {
            let confirmation = NSAlert()
            confirmation.messageText = "Publish a new version of \(url.lastPathComponent)?"
            confirmation.informativeText = "The previous version will remain in the history of \(branch)."
            confirmation.addButton(withTitle: "Publish")
            confirmation.addButton(withTitle: "Cancel")
            guard confirmation.runModal() == .alertFirstButtonReturn else { return }
        }
        let start = Transfer(label: url.lastPathComponent, size: 0, phase: "Checking")
        let target = branch
        transfer = start
        job = Task { [self] in
            defer { if transfer?.id == start.id { transfer = nil } }
            do {
                let published = try await api.upload(url, remote: path, branch: target, base: tree.commit,
                                                     limit: access.max_upload) { [weak self] count, size, hashing in
                    Task { @MainActor [weak self] in
                        guard self?.transfer?.id == start.id else { return }
                        self?.transfer?.bytes = count
                        self?.transfer?.size = size
                        self?.transfer?.phase = hashing ? "Checking" : (count == size ? "Publishing" : "Uploading")
                    }
                }
                try Task.checkCancellation()
                try await load(api, ref: target, newBranch: target, keepFolder: true)
                if self.tree?.commit == published { selection = path }
                notify("Published \(url.lastPathComponent) to \(target)")
            } catch { report(error) }
        }
    }

    func cancelTransfer() {
        job?.cancel()
        transfer = nil
        notify("Stopped transfer. Refresh to check the latest published version.")
    }
}
