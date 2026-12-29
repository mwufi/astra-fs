import SwiftUI
import AppKit

@main
struct AstraDesktopApp: App {
    @StateObject private var model = Workspace()
    @NSApplicationDelegateAdaptor(AstraDelegate.self) private var delegate
    @State private var showSyncMenu = true

    var body: some Scene {
        Window("Astra FS", id: "workspace") {
            Desktop(model: model)
                .onOpenURL { url in model.openDocument(url) }
                .background(WorkspaceOpener(delegate: delegate, model: model))
                .task { await model.openRequestedDrive() }
        }
        .windowResizability(.contentMinSize)
        .defaultSize(width: 1120, height: 710)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("Open Agent Link…") { model.sheet = .location }.keyboardShortcut("l")
                    .disabled(!model.connected || model.locked)
                Button("Upload File…") { model.chooseUpload() }.keyboardShortcut("u")
                    .disabled(!model.canUpload || model.locked)
                if model.personal {
                    Button("Copy Folder to Workspace…") { model.sheet = .folderCopy }
                        .keyboardShortcut("u", modifiers: [.command, .shift])
                        .disabled(!model.canCopyFolder || model.sheet != nil)
                    Button("Restore Folder to Mac…") { model.sheet = .folderRestore }
                        .disabled(model.restorePath == nil || model.locked || model.sheet != nil)
                }
                Button("Download Copy…") { if let item = model.selected { model.save(item) } }
                    .keyboardShortcut("s").disabled(model.selected?.isFile != true || model.locked)
                Divider()
                Button("Refresh Branch") { Task { await model.changeBranch() } }
                    .keyboardShortcut("r").disabled(!model.connected || model.locked || model.sheet != nil)
                Button("Version History") { Task { await model.history() } }
                    .keyboardShortcut("h", modifiers: [.command, .shift]).disabled(!model.connected || model.locked)
                if Companion.workspace != nil {
                    if model.offline != nil {
                        Button("Open Local Folder") { model.revealOffline() }
                            .keyboardShortcut("l", modifiers: [.command, .shift])
                    }
                    Button(model.offline == nil ? "Work Locally…" : "Manage Folder Sync…") {
                        model.sheet = .offline
                    }.disabled(!model.connected || model.locked || model.sheet != nil ||
                               (model.offline == nil && !model.canSyncFolder))
                }
                if Companion.finder != nil {
                    Divider()
                    Button("Finder Drive…") { model.sheet = .drive }
                        .disabled(!model.connected || model.locked || model.sheet != nil)
                    if model.mounted != nil {
                        Button("Eject Astra FS") { Task { await model.unmount() } }
                            .disabled(model.locked || model.driveClosing)
                    }
                }
            }
        }

        MenuBarExtra("Astra FS", systemImage: model.offline?.status.icon ?? "folder",
                     isInserted: Binding(get: { showSyncMenu && model.offline != nil },
                                         set: { if model.offline != nil { showSyncMenu = $0 } })) {
            WorkingFolderMenu(model: model)
        }
    }
}

private struct WorkspaceOpener: View {
    let delegate: AstraDelegate
    @ObservedObject var model: Workspace
    @Environment(\.openWindow) private var openWindow
    var body: some View {
        Color.clear.onAppear {
            delegate.workspace = model
            let open = openWindow
            delegate.showWorkspace = {
                NSApp.activate(ignoringOtherApps: true)
                open(id: "workspace")
            }
        }
    }
}

private struct WorkingFolderMenu: View {
    @ObservedObject var model: Workspace
    @Environment(\.openWindow) private var openWindow

    private func showApp() {
        NSApp.activate(ignoringOtherApps: true)
        openWindow(id: "workspace")
    }

    var body: some View {
        if let copy = model.offline {
            Text("Astra Offline · " + copy.status.title)
            Text(copy.selection.location)
            if let count = copy.status.deferredDownloads { Text(count) }
            Divider()
            Button("Open Local Folder") { model.revealOffline() }
            Button("Manage Folder Sync…") {
                showApp()
                model.sheet = .offline
            }.disabled(model.locked || model.sheet != nil)
            if !copy.status.paused {
                Button("Pause Sync") {
                    showApp()
                    Task { if model.sheet == nil { await model.pauseOffline() } }
                }.disabled(model.locked || model.sheet != nil)
            }
            Divider()
        }
        Button("Show Astra FS") { showApp() }
        Button("Quit Astra FS") { NSApp.terminate(nil) }
    }
}

@MainActor
final class AstraDelegate: NSObject, NSApplicationDelegate {
    weak var workspace: Workspace?
    var showWorkspace: (() -> Void)?

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        guard !hasVisibleWindows, let showWorkspace else { return true }
        showWorkspace()
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let workspace else { return .terminateNow }
        if workspace.locked {
            showWorkspace?()
            workspace.notify("Finish the current operation before quitting Astra FS.")
            return .terminateCancel
        }
        Task {
            let ready = await workspace.disconnect()
            if !ready { showWorkspace?() }
            sender.reply(toApplicationShouldTerminate: ready)
        }
        return .terminateLater
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        workspace?.offline == nil
    }
}

struct Desktop: View {
    @ObservedObject var model: Workspace
    @StateObject private var account = AccountSignIn()
    var body: some View {
        Group {
            if model.connected {
                Browser(model: model)
            } else {
                Welcome(model: model, account: account)
            }
        }
        .tint(Color(red: 0.26, green: 0.36, blue: 0.91))
        .frame(minWidth: 940, minHeight: 610)
        .onChange(of: model.connected, initial: true) {
            if model.connected { account.cancel() }
            else { account.welcome(launchingDrive: CommandLine.arguments.dropFirst().first == "--open-r2") }
        }
        .alert("Astra FS", isPresented: Binding(get: { model.error != nil }, set: { if !$0 { model.error = nil } })) {
            Button("OK") { model.error = nil }
        } message: { Text(model.error ?? "") }
        .sheet(item: $model.sheet, onDismiss: { model.pendingLink = "" }) { dialog in
            switch dialog {
            case .fork: BranchForm(model: model)
            case .history: History(model: model)
            case .endpoint: ConnectionInfo(model: model, account: account)
            case .location: LinkForm(model: model)
            case .drive: FinderDriveForm(model: model)
            case .offline: OfflineFolderForm(model: model)
            case .folderCopy: FolderTransferForm(model: model, restoring: false)
            case .folderRestore: FolderTransferForm(model: model, restoring: true)
            }
        }
    }
}

struct OrbitalArt: View {
    var body: some View {
        Canvas { context, size in
            let w = size.width
            let h = size.height
            let middle = CGPoint(x: w / 2, y: h * 0.52)
            context.fill(Path(CGRect(origin: .zero, size: size)), with: .linearGradient(
                Gradient(colors: [Color(red: 0.055, green: 0.082, blue: 0.20), Color(red: 0.12, green: 0.15, blue: 0.38),
                                  Color(red: 0.21, green: 0.24, blue: 0.56)]),
                startPoint: CGPoint(x: w * 0.45, y: 0), endPoint: CGPoint(x: w, y: h)))
            context.fill(Path(CGRect(origin: .zero, size: size)), with: .radialGradient(
                Gradient(colors: [Color.indigo.opacity(0.85), Color.blue.opacity(0)]),
                center: middle, startRadius: 0, endRadius: w * 0.8))
            for i in 0..<85 {
                let x = (sin(Double(i * 127 + 1)) + 1) * w * 0.5
                let y = (sin(Double(i * 251)) + 1) * h * 0.5
                let s = CGFloat(i % 4 == 0 ? 2.4 : 1.1)
                context.fill(Path(ellipseIn: CGRect(x: x, y: y, width: s, height: s)),
                             with: .color(.white.opacity(i % 3 == 0 ? 0.7 : 0.35)))
            }
            context.translateBy(x: middle.x, y: middle.y)
            context.rotate(by: Angle(degrees: -24))
            for i in 0..<6 {
                let a = w * (0.50 + CGFloat(i) * 0.11)
                let b = a * 0.38
                let ring = Path(ellipseIn: CGRect(x: -a, y: -b, width: 2*a, height: 2*b))
                context.stroke(ring, with: .color(.white.opacity(0.18 - Double(i)*0.021)), lineWidth: 0.85)
                let angle = Double(i)*2.4 + 1.1
                let center = CGPoint(x: a*cos(angle), y: b*sin(angle))
                if i < 3 {
                    let r: CGFloat = i == 1 ? 3.9 : 2.7
                    context.fill(Path(ellipseIn: CGRect(x: center.x-r, y: center.y-r, width: r*2, height: r*2)),
                                 with: .color(i == 1 ? Color.mint : .white))
                }
            }
        }
    }
}

struct Welcome: View {
    @ObservedObject var model: Workspace
    @ObservedObject var account: AccountSignIn
    @State private var advanced = false
    @State private var editingR2 = false

    var body: some View {
        HStack(spacing: 0) {
            ZStack {
                OrbitalArt()
                VStack(spacing: 0) {
                    Image(nsImage: NSApplication.shared.applicationIconImage)
                        .resizable().interpolation(.high).frame(width: 130, height: 130)
                        .shadow(color: .black.opacity(0.28), radius: 20, y: 12)
                    Text("Astra FS").font(.system(size: 38, weight: .semibold, design: .rounded))
                        .foregroundStyle(.white).padding(.top, 10)
                    Text("Open cloud files in Finder.\nStream the parts you need.")
                        .font(.system(size: 16)).lineSpacing(4).multilineTextAlignment(.center)
                        .foregroundStyle(.white.opacity(0.83)).padding(.top, 14)
                }
            }.frame(maxWidth: .infinity)
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if advanced {
                        Button { advanced = false; model.token = ""; model.remember = false } label: {
                            Label("Back", systemImage: "chevron.left")
                        }.buttonStyle(.link).controlSize(.regular)
                        Text("Connect to a gateway").font(.title.bold())
                        GatewayForm(model: model)
                    } else {
                        if !editingR2 {
                            if account.available {
                                AccountPanel(account: account, r2Available: Companion.r2 != nil)
                                Divider()
                            } else {
                                Text("Open a workspace").font(.system(size: 26, weight: .semibold))
                            }
                            if !model.pendingLink.isEmpty {
                                Text("Open your workspace to review the agent link.").foregroundStyle(.secondary)
                            }
                        }
                        if Companion.r2 != nil {
                            R2SignIn(model: model, editing: $editingR2, hosted: account.available)
                        }
                        if !editingR2 {
                            if Companion.workspace != nil {
                                Button {
                                    model.branch = "main"
                                    Task { await model.connect(localMode: true) }
                                } label: {
                                    Label("Open local workspace", systemImage: "internaldrive")
                                        .frame(maxWidth: .infinity)
                                }
                                if model.autoMountLocal && Companion.finder != nil {
                                    Button("Open without mounting the drive") {
                                        Task { await model.connect(localMode: true, skipMount: true) }
                                    }.buttonStyle(.link).controlSize(.regular)
                                }
                            }
                            Button { account.cancel(); advanced = true } label: {
                                Label("Advanced…", systemImage: "slider.horizontal.3")
                            }.buttonStyle(.link).controlSize(.regular)
                                .help("Connect to a gateway with an access token")
                        }
                    }
                    if let busy = model.busy {
                        HStack { ProgressView().controlSize(.small); Text(busy).foregroundStyle(.secondary) }
                    }
                }
                .frame(width: 384).padding(.vertical, 32).frame(maxWidth: .infinity)
            }
            .defaultScrollAnchor(.center)
            .onChange(of: editingR2) { if editingR2 { account.cancel() } }
            .disabled(model.locked)
            .textFieldStyle(.roundedBorder).controlSize(.large)
            .frame(maxWidth: .infinity)
        }
    }
}

private struct GatewayForm: View {
    @ObservedObject var model: Workspace

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            VStack(alignment: .leading, spacing: 7) {
                HStack {
                    Text("Server address").fontWeight(.medium)
                    Spacer()
                    if !model.savedAddresses.isEmpty {
                        Menu("Saved workspaces") {
                            ForEach(model.savedAddresses, id: \.self) { address in
                                Button(address) { model.address = address }
                            }
                        }.fixedSize()
                    }
                }
                TextField("https://astra.example.com", text: $model.address)
                    .onChange(of: model.address) { model.token = ""; model.remember = false }
                    .accessibilityLabel("Server address")
            }
            VStack(alignment: .leading, spacing: 7) {
                HStack {
                    Text("Access token").fontWeight(.medium)
                    Spacer()
                    Button("Choose file…") { model.chooseToken() }.buttonStyle(.link)
                }
                SecureField("Paste a token or choose a token file", text: $model.token)
                    .accessibilityLabel("Access token")
                if model.hasKey && model.token.isEmpty {
                    HStack {
                        Button("Use saved token") { Task { await model.connect(useKeychain: true) } }.buttonStyle(.link)
                        Spacer()
                        Button("Forget") { model.forget() }.buttonStyle(.link)
                    }
                } else if model.address.lowercased().hasPrefix("https://") {
                    Toggle(model.hasKey ? "Replace saved token" : "Remember in Keychain", isOn: $model.remember)
                        .controlSize(.regular)
                }
            }
            VStack(alignment: .leading, spacing: 7) {
                Text("Branch").fontWeight(.medium)
                TextField("main", text: $model.branch).accessibilityLabel("Branch")
            }
            Button { Task { await model.connect() } } label: {
                Text("Connect").fontWeight(.medium).frame(maxWidth: .infinity)
            }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                .disabled(model.address.isEmpty || model.token.isEmpty || !validBranch(model.branch))
        }
    }
}

struct Browser: View {
    @ObservedObject var model: Workspace

    var body: some View {
        HStack(spacing: 0) {
            Sidebar(model: model).frame(width: 184)
            Divider()
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Label(model.isPast ? "Pinned" : model.branch, systemImage: model.isPast ? "pin" : "arrow.triangle.branch")
                        .lineLimit(1).font(.headline)
                    Button { clipboard(model.tree?.commit ?? ""); model.notify("Copied commit ID") } label: {
                        Text(model.revision).font(.system(.callout, design: .monospaced)).foregroundStyle(.secondary)
                    }.buttonStyle(.plain).help("Copy the full commit ID")
                    if model.isPast {
                        Button("Return to latest") { Task { await model.changeBranch() } }.disabled(model.locked)
                    }
                    Spacer()
                    if let busy = model.busy {
                        ProgressView().controlSize(.small)
                        Text(busy).font(.callout).foregroundStyle(.secondary)
                    }
                    controls
                }
                .padding(.horizontal, 16).frame(height: 52)
                Divider()
                if let warning = model.drive?.favoriteWarning {
                    Label(warning, systemImage: "exclamationmark.triangle")
                        .font(.callout.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 16).padding(.vertical, 9)
                        .background(Color.orange.opacity(0.12))
                    Divider()
                }
                HStack(spacing: 0) {
                    Files(model: model).frame(minWidth: 242, idealWidth: 288, maxWidth: 314)
                    Divider()
                    Group {
                        if let item = model.selected, let tree = model.tree, let api = model.api {
                            Preview(model: model, item: item, commit: tree.commit, api: api)
                                .id(tree.commit + item.path + model.openID.uuidString)
                        } else {
                            Summary(model: model)
                        }
                    }.frame(minWidth: 405, maxWidth: .infinity, maxHeight: .infinity)
                }
                Divider()
                status
            }
        }
    }

    private var controls: some View {
        HStack(spacing: 14) {
            Button { model.sheet = .location } label: { Image(systemName: "link") }
                .help("Open agent link (⌘L)").accessibilityLabel("Open agent link")
            Button { Task { await model.changeBranch() } } label: { Image(systemName: "arrow.clockwise") }
                .help("Refresh branch (⌘R)").accessibilityLabel("Refresh branch")
            Button { Task { await model.history() } } label: { Image(systemName: "clock.arrow.circlepath") }
                .help("Version history").accessibilityLabel("Version history")
            if Companion.finder != nil {
                Button {
                    if model.mounted == nil { model.sheet = .drive } else { Task { await model.showInFinder() } }
                } label: { Image(systemName: "externaldrive") }
                    .disabled(!model.canOpenDrive)
                    .help("Open the Astra FS drive in Finder").accessibilityLabel("Open in Finder")
                if model.mounted != nil {
                    Button { Task { await model.unmount() } } label: { Image(systemName: "eject") }
                        .disabled(model.driveClosing)
                        .help("Eject Astra FS").accessibilityLabel("Eject Astra FS")
                }
            }
            if model.personal && model.library == .files {
                Menu {
                    Button("Copy Folder to Workspace…") { model.sheet = .folderCopy }.disabled(!model.canCopyFolder)
                    Button("Restore Folder to Mac…") { model.sheet = .folderRestore }.disabled(model.restorePath == nil)
                } label: { Image(systemName: "folder.badge.plus") }
                    .fixedSize().help("Copy or restore a folder").accessibilityLabel("Copy or restore a folder")
            }
            if model.canUpload {
                Button { model.chooseUpload() } label: {
                    Label("Upload", systemImage: "arrow.up").font(.callout.weight(.medium))
                }.buttonStyle(.borderedProminent)
            }
        }.buttonStyle(.plain).font(.title3).disabled(model.locked)
    }

    private var status: some View {
        HStack(spacing: 9) {
            if let task = model.transfer {
                Text(task.phase).fontWeight(.medium)
                Text(task.label).lineLimit(1).truncationMode(.middle)
                Spacer()
                if task.size > 0 {
                    ProgressView(value: Double(task.bytes), total: Double(task.size)).frame(width: 120)
                    Text(fileBytes(task.bytes) + " of " + fileBytes(task.size)).monospacedDigit()
                }
                Button("Stop") { model.cancelTransfer() }.buttonStyle(.link)
            } else if let notice = model.notice {
                Image(systemName: "checkmark.circle").foregroundStyle(.green)
                Text(notice).lineLimit(1)
                Spacer()
            } else {
                Text(model.selected?.path ?? model.title).lineLimit(1).truncationMode(.middle)
                Spacer()
                Image(systemName: model.isPast || model.access?.writable(model.branch) != true ? "lock" : "pencil")
                Text(model.isPast ? "Pinned version" : (model.access?.writable(model.branch) == true ? "Can publish" : "Read only"))
            }
        }.font(.callout).foregroundStyle(.secondary).padding(.horizontal, 16).frame(height: 34)
    }
}

struct Sidebar: View {
    @ObservedObject var model: Workspace

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button { model.sheet = .endpoint } label: {
                HStack(spacing: 9) {
                    Image(nsImage: NSApplication.shared.applicationIconImage).resizable().frame(width: 37, height: 37)
                    VStack(alignment: .leading, spacing: 3) {
                        Text(model.title).lineLimit(1).font(.headline)
                        Label(model.r2 != nil ? "Cloudflare R2" : model.localMode ? "Local" : "Connected", systemImage: model.localMode ? "internaldrive" : "cloud")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Image(systemName: "chevron.down").font(.caption).foregroundStyle(.secondary)
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).help("Workspace details").padding(.horizontal, 12).frame(height: 70)
            Divider().padding(.horizontal, 12)
            title("Library")
            ForEach(Library.allCases) { category in
                Button { model.navigate(section: category) } label: {
                    HStack(spacing: 9) {
                        Image(systemName: category.icon).font(.system(size: 15)).frame(width: 20)
                            .foregroundStyle(Color.accentColor)
                        Text(category.rawValue)
                        Spacer()
                    }
                    .padding(.horizontal, 10).frame(height: 33).contentShape(Rectangle())
                    .background(model.library == category ? Color.accentColor.opacity(0.13) : .clear,
                                in: RoundedRectangle(cornerRadius: 7))
                }.buttonStyle(.plain).padding(.horizontal, 8)
            }
            title("Branch")
            Menu {
                ForEach(model.branches, id: \.self) { branch in
                    Button { Task { await model.changeBranch(branch) } } label: {
                        if model.branch == branch { Label(branch, systemImage: "checkmark") } else { Text(branch) }
                    }
                }
                if model.access?.fork == true {
                    Divider()
                    Button("New branch…") { model.sheet = .fork }
                }
            } label: {
                Text(model.branch).lineLimit(1)
            }
            .disabled(model.locked).padding(.horizontal, 14)
            Spacer()
            if Companion.workspace != nil {
                HStack(spacing: 8) {
                    if let copy = model.offline {
                        Button { model.revealOffline() } label: {
                            HStack(spacing: 8) {
                                Image(systemName: copy.status.icon).foregroundStyle(
                                    copy.status.attention ? Color.orange : Color.accentColor
                                )
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("Local folder").fontWeight(.medium)
                                    Text(copy.status.sidebarTitle).font(.caption).foregroundStyle(.secondary)
                                }
                            }.lineLimit(1)
                        }.help("Open Astra Offline in Finder")
                        Spacer(minLength: 2)
                        Button { model.sheet = .offline } label: { Image(systemName: "ellipsis.circle") }
                            .disabled(model.locked).help("Manage folder sync").accessibilityLabel("Manage folder sync")
                    } else {
                        Button { model.sheet = .offline } label: {
                            Label("Work locally…", systemImage: "arrow.down.circle")
                        }.disabled(!model.canSyncFolder)
                            .help(model.canSyncFolder ? "Keep a working copy of this folder on your Mac"
                                  : "Open a writable folder in All files to sync it")
                    }
                }.buttonStyle(.plain).padding(.horizontal, 16).padding(.vertical, 10)
            }
            if Companion.finder != nil {
                Button { model.sheet = .drive } label: {
                    HStack(spacing: 8) {
                        Image(systemName: model.driveRecovery == nil && model.drive?.favoriteWarning == nil
                              ? "externaldrive" : "exclamationmark.triangle")
                            .foregroundStyle(model.mounted == nil ? Color.primary : Color.accentColor)
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Finder drive…").fontWeight(.medium)
                            Text(model.drive == nil && model.driveRecovery == nil ? "On demand" : model.driveSummary)
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }.lineLimit(1)
                }.buttonStyle(.plain).disabled(model.locked).padding(.horizontal, 16)
                    .help(model.driveRecovery?.warning ?? (model.mounted == nil
                        ? "Open the drive or add Astra FS to Finder Favorites" : "Finder drive · " + model.driveSummary))
            }
            if model.r2 != nil {
                R2ReadSummary(bytes: model.r2Traffic?.received_bytes) { model.sheet = .endpoint }
                    .padding(.horizontal, 16).padding(.top, 14)
            }
            Button { model.sheet = .endpoint } label: { Label("Workspace details", systemImage: "info.circle") }
                .buttonStyle(.plain).padding(.horizontal, 16).padding(.vertical, 10)
            Button { Task { await model.disconnect() } } label: {
                Label(model.localMode ? "Close workspace" : "Disconnect", systemImage: "rectangle.portrait.and.arrow.right")
            }.buttonStyle(.plain).disabled(model.locked).padding(.horizontal, 16).padding(.bottom, 18)
        }.background(.regularMaterial)
    }

    private func title(_ value: String) -> some View {
        Text(value).font(.callout.weight(.semibold)).foregroundStyle(.secondary)
            .padding(.horizontal, 18).padding(.top, 22).padding(.bottom, 7)
    }
}

struct FinderDriveForm: View {
    @ObservedObject var model: Workspace
    @State private var automatic: Bool

    init(model: Workspace) {
        self.model = model
        _automatic = State(initialValue: model.automaticDrive)
    }

    private var writable: Bool {
        model.drive?.writable ?? (!model.connected || (!model.isPast && model.access?.writable(model.branch) == true))
    }

    private var scope: String {
        if let prefix = model.access?.subtree, !prefix.isEmpty { return "Edit inside \(prefix)" }
        return "Read & write"
    }

    private func open(pin: Bool) {
        model.sheet = nil
        Task {
            if !model.connected { await model.connect(localMode: true) }
            if model.connected, model.error == nil {
                await model.showInFinder(pin: pin, automatic: automatic)
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Image(systemName: "externaldrive").font(.system(size: 33)).foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 3) {
                    Text("On-demand Finder drive").font(.title2.bold())
                    Text("\(model.connected ? model.title : "On My Mac") · \(model.isPast ? model.revision : model.branch) · \(writable ? scope : "Read only")")
                        .lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
                }
            }
            Text(writable
                 ? "Open files in their usual apps. Saves, moves and deletions sync to this branch. If two people edit the same file, Astra FS keeps a conflict copy."
                 : "Open files in their usual apps. To edit them, open a writable branch.")
            .fixedSize(horizontal: false, vertical: true)
            Text("Astra FS reads data as apps request it. A preview or an editor can request the whole file.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            if let warning = model.driveRecovery?.warning {
                Label(warning, systemImage: "exclamationmark.triangle")
                    .font(.callout.weight(.medium)).fixedSize(horizontal: false, vertical: true)
                if model.driveRecovery == .pending {
                    Button("Dismiss save reminder") { model.dismissSaveReminder() }.buttonStyle(.link)
                }
            }
            if let status = model.drive {
                Label(model.driveClosing ? model.driveSummary : status.summary,
                      systemImage: status.retrying ? "arrow.triangle.2.circlepath" : "externaldrive")
                    .font(.callout.weight(.medium))
            }
            VStack(alignment: .leading, spacing: 6) {
                Label("Keep Astra FS in Favorites", systemImage: "sidebar.left").font(.headline)
                Text("Choose Pin Astra FS, then press Control–Command–T (⌃⌘T) in Finder with the Astra FS folder selected.")
                    .fixedSize(horizontal: false, vertical: true)
                if model.mounted == nil {
                    Text("This adds a shortcut. Return to Astra FS to open the drive.")
                        .fixedSize(horizontal: false, vertical: true)
                }
                Text("Open the “Astra FS” or “Files” disk inside the Favorite. Items beside the disk stay on this Mac.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }.padding(14).frame(maxWidth: .infinity, alignment: .leading)
                .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
            if !model.connected || model.localMode || model.r2.map(model.savedR2.contains) == true {
                Toggle("Mount automatically when I open this workspace", isOn: $automatic)
                    .disabled(!model.canOpenDrive)
                if automatic {
                    Text("Eject to pause. Reopen the workspace to reconnect.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            HStack {
                Button("Cancel") { model.sheet = nil }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("Pin Astra FS…") { open(pin: true) }.disabled(!model.canOpenDrive)
                Button(model.connected ? "Open in Finder" : "Open local drive") { open(pin: false) }
                    .disabled(!model.canOpenDrive)
                    .keyboardShortcut(.defaultAction)
            }
        }.padding(24).frame(width: 472)
    }
}
