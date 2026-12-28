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
    case history, fork, endpoint, location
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
    @Published var address = UserDefaults.standard.string(forKey: "origin") ?? ""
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
    @Published var sheet: Dialog?
    @Published var busy: String?
    @Published var transfer: Transfer?
    @Published var mounted: URL?
    @Published var notice: String?
    private var job: Task<Void, Never>?
    private var local: Companion?
    private var volume: Companion?
    private var noticeJob: Task<Void, Never>?
    private var remembered: Bool { UserDefaults.standard.string(forKey: "origin") == address && !address.isEmpty }
    var hasKey: Bool { remembered }
    var localMode: Bool { local != nil }
    var connected: Bool { api != nil && tree != nil }
    var locked: Bool { busy != nil || transfer != nil }
    var title: String { localMode ? "On My Mac" : api?.origin.url.host ?? "Workspace" }
    var revision: String { String((tree?.commit ?? "").prefix(10)) }
    var selected: RemoteFile? { tree?.entries.first { $0.path == selection } }
    var canUpload: Bool { !isPast && access?.writable(branch) == true && library == .files }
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
        guard !Task.isCancelled else { return }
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

    func connect(localMode: Bool = false, useKeychain: Bool = false) async {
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
                    UserDefaults.standard.set(address, forKey: "origin")
                }
            }
            token = ""
            remember = false
        } catch {
            if connected { token = "" }
            report(error)
        }
    }

    func disconnect() {
        job?.cancel()
        job = nil
        transfer = nil
        unmount()
        local?.stop()
        local = nil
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
    }

    func forget() {
        do {
            try Credentials.remove(SessionOrigin.validated(address))
            UserDefaults.standard.removeObject(forKey: "origin")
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
        if tree?.commit != snapshot.commit { unmount() }
        tree = snapshot
        branches = listed
        access = permissions
        if let newBranch { branch = newBranch }
        isPast = validID(ref)
        if !keepFolder || (!folder.isEmpty && !entries.contains { $0.isFolder && $0.path == folder }) {
            navigate()
        } else if !entries.contains(where: { $0.path == selection }) { selection = nil }
    }

    func changeBranch(_ name: String? = nil, commit: String? = nil) async {
        guard let api, !locked else { return }
        busy = "Loading snapshot…"
        defer { busy = nil }
        do {
            try await load(api, ref: commit ?? name ?? branch, newBranch: name, keepFolder: name == nil)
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

    func showInFinder() async {
        guard let api, let tree, !locked else { return }
        if let mounted, volume?.process.isRunning == true {
            reveal(mounted)
            return
        }
        unmount()
        busy = "Mounting in Finder…"
        defer { busy = nil }
        do {
            let bridge = Companion(local: false)
            let mount = try await bridge.mount(api.origin, commit: tree.commit)
            volume = bridge
            mounted = mount
            bridge.process.terminationHandler = { [weak self, weak bridge] _ in
                Task { @MainActor in
                    if let self, let bridge, self.volume === bridge { self.mounted = nil; self.volume = nil }
                }
            }
            reveal(mount)
        } catch { report(error) }
    }

    private func reveal(_ mount: URL) {
        // Never perform synchronous LaunchServices openURL on a network root.
        let first = entries.first { $0.parent.isEmpty && $0.kind != "link" }
        let name = first.map { $0.path + ($0.isFinderLink ? ".astrafile" : "") }
        let target = name.map { URL(fileURLWithPath: mount.path + "/" + $0, isDirectory: first?.isFolder ?? false) }
        NSWorkspace.shared.activateFileViewerSelecting([target ?? mount])
    }

    func openDocument(_ url: URL) {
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
        guard let mounted, volume?.process.isRunning == true,
              let item = FileLink.resolve(url, volume: mounted, entries: entries) else {
            error = "Open a file link on the active Astra Finder volume."
            return
        }
        navigate(item.parent)
        open(item)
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

    func unmount() {
        volume?.stop()
        volume = nil
        mounted = nil
    }

    func copyAgent() {
        guard let api, let tree else { return }
        var commands = ["export ASTRA_URL=\(quoted(api.origin.url.absoluteString))",
                        "export ASTRA_PIN=\(quoted(tree.commit))"]
        if !isPast { commands.append("export ASTRA_BRANCH=\(quoted(branch))") }
        if localMode, let resources = Companion.workspace, let python = Companion.python {
            let secret = Companion.home.appendingPathComponent("access/agent.token").path
            let client = resources.deletingLastPathComponent().appendingPathComponent("scripts/astra.py").path
            commands.append("export ASTRA_TOKEN_FILE=\(quoted(secret))")
            commands.append("\(quoted(python.path)) -I -B \(quoted(client)) ls --ref \"$ASTRA_PIN\"")
        } else {
            commands.append(#"python3 scripts/astra.py ls --ref "$ASTRA_PIN""#)
        }
        clipboard(commands.joined(separator: "\n"))
        notify("Copied commands without token contents")
    }

    func save(_ file: RemoteFile) {
        guard let api, let tree, let size = file.size, !locked else { return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = file.name
        panel.title = "Download the full file (\(fileBytes(size)))"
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
