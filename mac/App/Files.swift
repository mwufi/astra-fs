import SwiftUI

extension RemoteFile {
    var icon: String {
        if isFolder { return "folder.fill" }
        if isVideo { return "play.rectangle.fill" }
        if isImage { return "photo.fill" }
        if isText { return "doc.text.fill" }
        if kind == "link" { return "link" }
        if ["blend", "usd", "usda", "usdz", "obj", "glb"].contains(ext) { return "cube.fill" }
        return "doc.fill"
    }
    var color: Color {
        if isFolder { return Color(red: 0.18, green: 0.60, blue: 0.95) }
        if isVideo { return .indigo }
        if isImage { return .teal }
        if isText { return .secondary }
        return .orange
    }
}

struct Files: View {
    @ObservedObject var model: Workspace
    private var title: String { model.folder.split(separator: "/").last.map(String.init) ?? model.library.rawValue }
    var body: some View {
        let files = model.visible
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                if !model.folder.isEmpty {
                    Button {
                        model.navigate(model.folder.split(separator: "/").dropLast().joined(separator: "/"))
                    } label: { Image(systemName: "chevron.left") }.buttonStyle(.plain).help("Enclosing folder")
                }
                Text(title).font(.title3.weight(.semibold)).lineLimit(1).help(model.folder)
                Spacer()
                Text("\(files.count)").font(.callout).foregroundStyle(.secondary).monospacedDigit()
            }.padding(.horizontal, 16).padding(.vertical, 15)
            HStack(spacing: 5) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField("Search files", text: $model.search).textFieldStyle(.plain)
                    .accessibilityLabel("Search files")
                if !model.search.isEmpty {
                    Button { model.search = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary).accessibilityLabel("Clear search")
                }
            }.padding(7).background(.quaternary.opacity(0.55), in: RoundedRectangle(cornerRadius: 7))
                .padding(.horizontal, 12).padding(.bottom, 12)
            if files.isEmpty {
                ContentUnavailableView(model.search.isEmpty ? "No files" : "No matches",
                                       systemImage: model.search.isEmpty ? "folder" : "magnifyingglass")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    LazyVStack(spacing: 2) {
                        ForEach(files) { file in
                            Button { model.open(file) } label: {
                                HStack(spacing: 10) {
                                    Image(systemName: file.icon).font(.system(size: 21))
                                        .foregroundStyle(file.color).frame(width: 28)
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(file.name).font(.body.weight(.medium)).lineLimit(1).truncationMode(.middle)
                                        if !file.parent.isEmpty && (model.library != .files || !model.search.isEmpty) {
                                            Text(file.parent).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                                        } else if let size = file.size {
                                            Text(fileBytes(size)).font(.caption).foregroundStyle(.secondary)
                                        }
                                    }
                                    Spacer(minLength: 3)
                                    if file.isFolder {
                                        Image(systemName: "chevron.right").font(.caption).foregroundStyle(.tertiary)
                                    }
                                }
                                .padding(.horizontal, 9).frame(height: 51, alignment: .leading)
                                .background(model.selection == file.path ? Color.accentColor.opacity(0.14) : .clear,
                                            in: RoundedRectangle(cornerRadius: 7))
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain).help(file.path)
                            .contextMenu {
                                Button(file.isFolder ? "Open Folder" : "Preview") { model.open(file) }
                                if file.isFolder && model.offline == nil && Companion.workspace != nil {
                                    Button("Work Locally…") {
                                        model.navigate(file.path)
                                        model.sheet = .offline
                                    }.disabled(!model.canSync(file.path))
                                }
                                Button("Copy Path") { clipboard(file.path) }
                                if model.mountedItem(file) != nil {
                                    Button("Show in Finder") { model.revealMounted(file) }
                                }
                                if file.isFile, let tree = model.tree {
                                    Button("Copy Agent Link") {
                                        clipboard(SnapshotLink(commit: tree.commit, path: file.path).text)
                                        model.notify("Copied link to this version")
                                    }
                                }
                                if file.isFile {
                                    Button("Download Copy…") { model.save(file) }.disabled(model.locked)
                                }
                            }
                        }
                    }.padding(.horizontal, 8).padding(.bottom, 8)
                }.id(model.folder + model.library.id)
            }
        }
    }
}

struct OfflineFolderForm: View {
    @ObservedObject var model: Workspace
    @State private var limit: Int64 = 32 << 20
    @State private var resume = true
    @State private var editing: OfflineCopy?
    @State private var confirmRemoval = false

    private func settings(_ copy: OfflineCopy) {
        model.beginFolderSettings()
        limit = copy.selection.fileLimit
        resume = copy.resume
        editing = copy
    }

    @ViewBuilder
    private func deletions(_ side: String, _ count: Int?, _ paths: [String]?) -> some View {
        if let count, count > 0 {
            VStack(alignment: .leading, spacing: 3) {
                Text("\(side) · \(count) to remove").fontWeight(.medium)
                if let paths, !paths.isEmpty {
                    let names = paths.map { $0.components(separatedBy: .newlines).joined(separator: " ") }
                    Text(verbatim: names.joined(separator: ", ") + (paths.count < count ? " …" : ""))
                        .lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
                }
            }
        }
    }

    var body: some View {
        let presentation = model.sheetID
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Label(model.offline == nil ? "Work locally" : "Astra Offline · Folder sync", systemImage: "folder")
                    .font(.title2.bold())
                Spacer()
                Button { model.sheet = nil } label: { Image(systemName: "xmark.circle.fill") }
                    .font(.title2).foregroundStyle(.secondary).buttonStyle(.plain)
                    .keyboardShortcut(.cancelAction).accessibilityLabel("Close")
            }
            if let copy = model.offline, editing == nil || [.review, .moved].contains(copy.status.phase) {
                Text(copy.selection.location).lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
                VStack(alignment: .leading, spacing: 8) {
                    Label(copy.status.title, systemImage: copy.status.icon)
                        .font(.headline).foregroundStyle(copy.status.attention ? Color.orange : Color.primary)
                    Text(copy.status.reason)
                    Text("Dot names and protected files, including .key bundles, are not synced or counted in this status.")
                        .font(.callout).foregroundStyle(.secondary)
                    if copy.status.phase == .review {
                        deletions("On this Mac", copy.status.deletesHere, copy.status.sampleHere)
                        deletions("In the workspace", copy.status.deletesThere, copy.status.sampleThere)
                    }
                    if copy.status.conflicts > 0 {
                        Text("Conflict copies created this session · \(copy.status.conflicts)").foregroundStyle(.orange)
                    }
                    if let count = copy.status.deferredDownloads {
                        Text(count).fontWeight(.medium)
                        Text("Files over the limit may be missing or out of date in Astra Offline. Check the workspace before replacing them.")
                            .foregroundStyle(.secondary)
                    }
                    if copy.status.deferredConflicts > 0 {
                        Text("Unsent local edits · \(copy.status.deferredConflicts)").foregroundStyle(.orange)
                        Text("Raise the download limit to keep both versions.").foregroundStyle(.secondary)
                    }
                }.fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(14).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))
                if !copy.status.paused {
                    Group {
                        if model.resumePending {
                            Text("The resume setting will be saved when the first sync finishes. Keep this workspace and branch open until then.")
                        } else if copy.resume {
                            Text("Sync continues when the window closes and resumes when you reopen this workspace. Pausing keeps your files on this Mac.")
                        } else {
                            Text("Sync continues when the window closes. Pausing or quitting keeps your files on this Mac.")
                        }
                    }.font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                HStack {
                    if copy.status.phase == .review {
                        Button("Resume sync…") { confirmRemoval = true }
                            .disabled(model.locked || copy.status.reviewKey == nil)
                            .confirmationDialog("Apply deletions and resume sync?", isPresented: $confirmRemoval) {
                                Button("Apply and resume", role: .destructive) {
                                    Task {
                                        guard model.sheetID == presentation else { return }
                                        editing = nil
                                        await model.reviewWorkingFolder(copy, .confirmDeletions)
                                    }
                                }
                                Button("Cancel", role: .cancel) {}
                            } message: {
                                Text("This removes \(copy.status.deletesHere ?? 0) items on this Mac and \(copy.status.deletesThere ?? 0) in the workspace. If the list changes, Astra FS will ask again.")
                            }
                    } else if ![.moved, .stopping, .history].contains(copy.status.phase) {
                        Button(copy.status.paused ? "Review settings…" : "Change settings…") { settings(copy) }
                            .buttonStyle(.link).disabled(model.locked)
                    }
                    Spacer()
                    Button("View workspace folder") {
                        model.sheet = nil
                        model.navigate(copy.selection.subtree)
                    }.buttonStyle(.link).disabled(model.locked || copy.status.phase == .moved)
                }
                Divider()
                Text("Choose Pin Astra Offline, then press Control–Command–T (⌃⌘T) in Finder to add the folder to Favorites.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button(copy.status.paused ? "Stop sync" : "Pause sync") {
                        Task { if model.sheetID == presentation { await model.pauseOffline() } }
                    }.disabled(model.locked)
                    Spacer()
                    Button("Pin Astra Offline…") { model.sheet = nil; model.revealOffline(pin: true) }
                        .help("Press ⌃⌘T with Astra Offline selected")
                    Button("Open local folder") { model.sheet = nil; model.revealOffline() }
                        .keyboardShortcut(.defaultAction)
                }
            } else if let tree = model.tree, let target = editing?.selection ?? model.setupFolder {
                let selection = OfflineSelection(branch: target.branch, subtree: target.subtree,
                                                 commit: target.commit, fileLimit: limit)
                let plan = selection.estimate(tree)
                Text((model.r2?.display ?? model.title) + " / " + selection.location)
                    .lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
                if editing == nil && !model.locked && !model.matchesSetup(selection) {
                    Text("The folder or branch changed. Close this window and review the folder again.")
                        .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                } else {
                    Text("Edit files in Astra Offline, even without a connection. When connected, edits and deletions sync both ways.")
                        .fixedSize(horizontal: false, vertical: true)
                }
                VStack(alignment: .leading, spacing: 10) {
                    Picker("Download limit", selection: $limit) {
                        Text("32 MiB each").tag(Int64(32 << 20))
                        Text("256 MiB each").tag(Int64(256 << 20))
                        Text("1 GiB each").tag(Int64(1 << 30))
                        Text("No size limit").tag(Int64(0))
                    }.disabled(model.locked)
                    HStack {
                        Label("Up to \(plan.files) \(plan.files == 1 ? "file" : "files") · \(fileBytes(plan.bytes))",
                              systemImage: "internaldrive")
                        Spacer()
                        if plan.deferred > 0 { Text("\(plan.deferred) over limit") }
                    }.font(.callout.weight(.medium)).monospacedDigit()
                    VStack(alignment: .leading, spacing: 4) {
                        if limit > 0 {
                            Text("Files above the download limit may be missing or out of date in Astra Offline.")
                        }
                        Text("Dot names and protected files are excluded. This estimate may include protected files.")
                    }.font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }.padding(14).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))
                Toggle("Resume sync when I reopen this workspace", isOn: $resume).disabled(model.locked)
                HStack {
                    Button("Cancel") { model.sheet = nil }
                    Spacer()
                    if let editing {
                        Button(editing.status.paused ? "Resume sync" : "Apply settings") {
                            Task {
                                guard model.sheetID == presentation else { return }
                                await model.reviewWorkingFolder(editing, .settings(limit: limit, resume: resume))
                                self.editing = nil
                            }
                        }.keyboardShortcut(.defaultAction)
                            .disabled(!editing.status.paused && limit == editing.selection.fileLimit && resume == editing.resume)
                    } else {
                        Button("Sync and open in Finder") {
                            Task {
                                guard model.sheetID == presentation else { return }
                                await model.startOffline(selection, resume: resume, showInFinder: true)
                            }
                        }.keyboardShortcut(.defaultAction).disabled(!model.matchesSetup(selection))
                    }
                }.disabled(model.locked)
            } else if let busy = model.busy {
                ProgressView(busy).controlSize(.small)
            } else {
                Text("In All files, open a folder on a writable branch. If your agent has a limited write grant, choose a folder inside that grant.")
                    .fixedSize(horizontal: false, vertical: true)
            }
        }.padding(24).frame(width: 492)
    }
}

struct Summary: View {
    @ObservedObject var model: Workspace

    private var folder: String { model.library == .files ? model.folder : "" }

    private var folderHint: String {
        if let copy = model.offline {
            if copy.status.paused { return "Folder sync is paused. Open Manage sync to review your local copy." }
            if copy.status.phase == .retrying { return copy.status.reason }
            if copy.status.attention { return "Check your local edits in Manage sync before switching machines." }
            if copy.status.phase == .ready, let count = copy.status.deferredDownloads {
                return "\(count). Check the workspace before replacing a missing or outdated local file."
            }
            return "Edits in Astra Offline sync in the background."
        }
        if !model.canSyncFolder {
            return "Use the Finder drive for on-demand files. Open a writable folder in All files to work locally."
        }
        return "Work locally to edit files on this Mac. The Finder drive lets you open larger files on demand."
    }

    var files: [RemoteFile] {
        let prefix = folder.isEmpty ? "" : folder + "/"
        return model.entries.filter { $0.isFile && $0.path.utf8.starts(with: prefix.utf8) }
    }

    var body: some View {
        let files = self.files
        let recent = files.filter { !$0.isVideoCompanion }.sorted { $0.mtime > $1.mtime }.prefix(4)
        let size = files.reduce(Int64(0)) { partial, item in
            let sum = partial.addingReportingOverflow(item.size ?? 0)
            return sum.overflow ? Int64.max : sum.partialValue
        }
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 12) {
                Image(systemName: folder.isEmpty ? (model.localMode ? "internaldrive" : "icloud") : "folder")
                    .font(.system(size: 32, weight: .light)).foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 5) {
                    let title = folder.isEmpty ? model.r2?.display ?? model.title : folder
                    Text(title).font(.system(size: 22, weight: .semibold))
                        .lineLimit(1).truncationMode(.middle).help(title)
                    Text("\(files.count) \(files.count == 1 ? "file" : "files")  ·  \(fileBytes(size))" +
                         (model.isPast ? "  ·  Pinned version" : ""))
                        .foregroundStyle(.secondary)
                }
            }
            if model.library == .files {
                HStack(spacing: 10) {
                    if Companion.workspace != nil && model.canUpload {
                        if let copy = model.offline, copy.selection.subtree.utf8.elementsEqual(folder.utf8) {
                            Button("Open local folder") { model.revealOffline() }.buttonStyle(.borderedProminent)
                            Button("Manage sync…") { model.sheet = .offline }.disabled(model.locked)
                        } else if model.offline == nil {
                            Button { model.sheet = .offline } label: {
                                Label("Work locally…", systemImage: "arrow.down.circle")
                            }.buttonStyle(.borderedProminent).disabled(!model.canSyncFolder)
                                .help("Keep a local copy in Finder and sync changes in the background")
                        }
                    }
                    if model.personal {
                        Menu("More") {
                            if model.canUpload {
                                Button("Copy Folder to Workspace…") { model.sheet = .folderCopy }
                                    .disabled(!model.canCopyFolder)
                            }
                            if model.restorePath != nil {
                                Button("Restore Folder to Mac…") { model.sheet = .folderRestore }
                            }
                            if Companion.finder != nil {
                                Button(model.mounted == nil ? "Connect On-Demand Drive…" : "Open On-Demand Drive") {
                                    if model.mounted == nil { model.sheet = .drive }
                                    else { Task { await model.showInFinder() } }
                                }.disabled(!model.canOpenDrive)
                                Button("Pin Drive in Finder…") { model.sheet = .drive }
                                    .disabled(!model.canOpenDrive)
                            }
                        }.fixedSize().disabled(model.locked)
                    }
                }
            }
            Divider()
            if !files.isEmpty {
                Text("Recently modified").font(.headline)
                ForEach(recent) { file in
                    Button { model.selection = file.path } label: {
                        HStack(spacing: 10) {
                            Image(systemName: file.icon).foregroundStyle(file.color).frame(width: 22)
                            Text(file.path).lineLimit(1).truncationMode(.middle)
                            Spacer()
                            Text(fileBytes(file.size ?? 0)).foregroundStyle(.secondary)
                        }.contentShape(Rectangle())
                    }.buttonStyle(.plain)
                }
            } else if model.canUpload {
                if model.personal {
                    Text(model.r2 == nil
                         ? "Copy files into this local workspace."
                         : "Copy a folder to R2 and verify its contents. The original stays on your Mac.")
                        .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    HStack {
                        Button("Copy Folder…") { model.sheet = .folderCopy }.disabled(!model.canCopyFolder)
                        Button("Upload File…") { model.chooseUpload() }.disabled(model.locked)
                    }
                } else {
                    Text("Upload a file or publish one from an agent.").foregroundStyle(.secondary)
                    Button("Upload File…") { model.chooseUpload() }
                }
            }
            Spacer()
            Label(folderHint, systemImage: "internaldrive")
                .font(.callout).foregroundStyle(.secondary).lineSpacing(3)
                .fixedSize(horizontal: false, vertical: true)
                .padding(14).frame(maxWidth: .infinity, alignment: .leading)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))
        }.frame(maxWidth: 610, maxHeight: .infinity, alignment: .topLeading).padding(30)
    }
}

struct LinkForm: View {
    @ObservedObject var model: Workspace
    var body: some View {
        let link = SnapshotLink(model.pendingLink)
        VStack(alignment: .leading, spacing: 16) {
            Text("Open agent link").font(.title2.weight(.semibold))
            Text("Use your current access to open a pinned file on \(model.title).")
                .foregroundStyle(.secondary)
            TextField("astrafs://view/…", text: $model.pendingLink)
                .textFieldStyle(.roundedBorder).accessibilityLabel("Agent link")
            if let link {
                Label(link.path, systemImage: "doc").lineLimit(2).truncationMode(.middle)
                HStack {
                    Text(String(link.commit.prefix(12))).font(.system(.body, design: .monospaced))
                    if let at = link.at {
                        Text("Jump to \(at.formatted(.number.precision(.fractionLength(0...6)))) seconds")
                    }
                }.foregroundStyle(.secondary)
            } else if !model.pendingLink.isEmpty {
                Text("Paste a link created by Astra FS or the agent’s link command.").foregroundStyle(.orange)
            }
            HStack {
                Spacer()
                Button("Cancel") { model.sheet = nil }.keyboardShortcut(.cancelAction)
                Button("Open Version") {
                    guard let link else { return }
                    model.sheet = nil
                    Task { await model.visit(link) }
                }.keyboardShortcut(.defaultAction).disabled(link == nil || model.locked)
            }
        }.padding(26).frame(width: 480)
    }
}

struct BranchForm: View {
    @ObservedObject var model: Workspace
    @State private var name = ""
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("New branch").font(.title2.weight(.semibold))
            Text("Start at \(model.revision) without copying the files.").foregroundStyle(.secondary)
            TextField("Branch name", text: $name).textFieldStyle(.roundedBorder)
            HStack {
                Spacer()
                Button("Cancel") { model.sheet = nil }.keyboardShortcut(.cancelAction)
                Button("Create") {
                    model.sheet = nil
                    Task { await model.fork(name) }
                }.keyboardShortcut(.defaultAction).disabled(!validBranch(name) || model.branches.contains(name))
            }
        }.padding(22).frame(width: 390)
    }
}

struct History: View {
    @ObservedObject var model: Workspace
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Version history").font(.title2.weight(.semibold))
            Text("Open a previous version of \(model.branch) in read-only mode.").foregroundStyle(.secondary)
            List(model.changes) { revision in
                Button {
                    model.sheet = nil
                    Task { await model.changeBranch(commit: revision.id) }
                } label: {
                    HStack {
                        VStack(alignment: .leading, spacing: 5) {
                            Text(revision.title.isEmpty ? "Snapshot" : revision.title).lineLimit(1)
                            HStack {
                                Text(String(revision.id.prefix(10))).monospaced()
                                Text(revision.date.formatted())
                            }.font(.callout).foregroundStyle(.secondary)
                        }
                        Spacer()
                        if revision.id == model.tree?.commit { Image(systemName: "checkmark") }
                        else { Image(systemName: "chevron.right").foregroundStyle(.secondary) }
                    }.padding(.vertical, 4).contentShape(Rectangle())
                }.buttonStyle(.plain)
            }.listStyle(.inset)
            HStack {
                Text("Up to 40 recent versions").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("Done") { model.sheet = nil }.keyboardShortcut(.cancelAction)
            }
        }.padding(22).frame(width: 500, height: 430)
    }
}

struct WorkspaceDetailsHeader: View {
    @ObservedObject var account: AccountSignIn
    @Binding var showingAccount: Bool

    var body: some View {
        HStack {
            Text("Workspace details").font(.title2.weight(.semibold))
            Spacer()
            if account.available && account.identity == nil {
                Button {
                    // Direct drive launches skip the account lookup. Only
                    // check for a saved session when the user asks.
                    showingAccount = true
                    account.resume()
                } label: {
                    Label("Sign in to Astra…", systemImage: "person.badge.key.fill")
                }
                .disabled(account.stage != .idle)
                .accessibilityLabel("Sign in to Astra")
                .help("Check for a saved Astra session or sign in with a passkey. Your workspace stays connected.")
            }
        }
        if account.identity != nil {
            AccountBadge(account: account)
            Text("Signing out of Astra keeps this workspace open.").font(.callout).foregroundStyle(.secondary)
            Divider()
        } else if account.issue == .localLogout || account.issue == .keychain {
            Text(account.issue?.message ?? "").font(.callout).foregroundStyle(.secondary)
        }
    }
}

struct ConnectionInfo: View {
    @ObservedObject var model: Workspace
    @ObservedObject var account: AccountSignIn
    @State private var showingAccount = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if showingAccount && account.identity == nil {
                if account.stage == .idle || account.stage == .checking {
                    Button { showingAccount = false } label: {
                        Label("Workspace details", systemImage: "chevron.left")
                    }.buttonStyle(.link).keyboardShortcut(.cancelAction)
                        .accessibilityLabel("Back to workspace details")
                }
                AccountPanel(account: account, workspaceOpen: true)
            } else {
                details
            }
        }
        .padding(22).frame(width: 450)
        .onChange(of: account.identity) {
            if account.identity != nil { showingAccount = false }
        }
        .onDisappear { if showingAccount { account.cancel() } }
    }

    private var details: some View {
        VStack(alignment: .leading, spacing: 16) {
            WorkspaceDetailsHeader(account: account, showingAccount: $showingAccount)
            Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 10) {
                GridRow {
                    Text("Server").foregroundStyle(.secondary)
                    Text(model.api?.origin.url.absoluteString ?? "").lineLimit(2).textSelection(.enabled)
                }
                GridRow {
                    Text(model.isPast ? "Return branch" : "Branch").foregroundStyle(.secondary)
                    Text(model.branch).textSelection(.enabled)
                }
                GridRow {
                    Text("Version").foregroundStyle(.secondary)
                    Text(model.tree?.commit ?? "").font(.system(.caption, design: .monospaced)).textSelection(.enabled)
                }
                GridRow {
                    Text("Publishing").foregroundStyle(.secondary)
                    Text(model.access?.branch == "*" ? "All branches" : model.access?.branch ?? "Read only")
                }
                if let prefix = model.access?.subtree {
                    GridRow {
                        Text("Write path").foregroundStyle(.secondary)
                        Text(prefix)
                    }
                }
            }
            Divider()
            if let r2 = model.r2 {
                R2Details(profile: r2, counters: model.r2Traffic)
            } else if model.localMode {
                Text("This workspace uses local storage. Agents on this Mac can connect while the workspace is open.")
            } else {
                Text("Paste the setup first. It clears any previous token path and pins this version. Then set ASTRA_TOKEN_FILE to the agent’s own private token file.")
                if let host = model.api?.origin.url.host?.lowercased(),
                   ["127.0.0.1", "localhost", "[::1]", "::1"].contains(host) {
                    Text("This address works only on this Mac. A remote agent needs its own tunnel or HTTPS address.")
                        .foregroundStyle(.secondary)
                }
            }
            HStack {
                Button(model.personal ? "Copy local agent setup" : "Copy agent setup") { model.copyAgent(); model.sheet = nil }
                Spacer()
                Button("Done") { model.sheet = nil }.keyboardShortcut(.defaultAction)
            }
        }
    }
}
