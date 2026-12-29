import AppKit
import SwiftUI

struct FolderTransferForm: View {
    @ObservedObject var model: Workspace
    let restoring: Bool
    @State private var local: URL?
    @State private var path = ""
    @State private var restoreRevision: String?
    @State private var plan: FolderReceipt?
    @State private var published: FolderReceipt?
    @State private var complete: FolderReceipt?
    @State private var progress: FolderProgress?
    @State private var operation: UUID?
    @State private var issue: String?

    // A Finder or offline sync can advance the tree while the sheet is open.
    // Keep the user's chosen path and version together, including across redraws.
    init(model: Workspace, restoring: Bool) {
        self.model = model
        self.restoring = restoring
        _path = State(initialValue: restoring ? model.restorePath ?? "" : "")
        _restoreRevision = State(initialValue: restoring ? model.tree?.commit : nil)
    }

    private var running: Bool { operation != nil }
    private var selectedRevision: String? { restoring ? restoreRevision : model.tree?.commit }
    private var target: String { model.r2.map { "R2 · " + $0.display } ?? "On My Mac" }
    private var command: String {
        if restoring { return "Restore Folder" }
        if published != nil { return "Retry Verification" }
        if plan == nil { return "Review Folder" }
        return "Copy and Verify"
    }
    private var title: String {
        if complete != nil { return restoring ? "Folder restored" : "Copy verified" }
        if published != nil { return "Verify published copy" }
        return restoring ? "Restore folder to Mac" : "Copy folder to workspace"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 14) {
                Image(systemName: complete != nil ? "checkmark.seal.fill" :
                        restoring ? "arrow.down.circle" : "folder.badge.plus")
                    .font(.system(size: 34)).foregroundStyle(complete != nil ? Color.green : Color.accentColor)
                VStack(alignment: .leading, spacing: 4) {
                    Text(title).font(.title2.bold())
                    Text("\(target)  ·  \(model.isPast ? model.revision : model.branch)")
                        .foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                }
            }
            Divider()
            VStack(alignment: .leading, spacing: 7) {
                HStack {
                    Text(restoring ? "New folder on this Mac" : "Folder on this Mac").font(.headline)
                    Spacer()
                    if !running && published == nil && complete == nil {
                        Button("Choose…") { choose() }
                    }
                }
                Text(local?.path ?? (restoring ? "Choose a new name and location." : "Select a folder to review."))
                    .textSelection(.enabled).lineLimit(3).truncationMode(.middle).foregroundStyle(.secondary)
            }
            VStack(alignment: .leading, spacing: 7) {
                Text(restoring || published != nil || complete != nil ? "Folder in workspace" : "New workspace path")
                    .font(.headline)
                if restoring || plan != nil {
                    Text(path).textSelection(.enabled).lineLimit(3).truncationMode(.middle)
                } else {
                    TextField("Projects/demo/node_modules", text: $path).textFieldStyle(.roundedBorder)
                        .disabled(running).accessibilityLabel("New workspace path")
                }
            }
            if let details = complete ?? plan {
                HStack(spacing: 16) {
                    Text(fileBytes(details.bytes)).fontWeight(.semibold)
                    Text("\(details.files) \(details.files == 1 ? "file" : "files")")
                    Text("\(details.directories) \(details.directories == 1 ? "folder" : "folders")")
                    Text("\(details.links) \(details.links == 1 ? "link" : "links")")
                }.monospacedDigit().padding(12).frame(maxWidth: .infinity, alignment: .leading)
                    .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
            }
            if let pin = (complete ?? published)?.commit ?? restoreRevision {
                Text("Version \(pin)").font(.system(.caption, design: .monospaced))
                    .lineLimit(2).textSelection(.enabled).foregroundStyle(.secondary)
                if model.tree?.commit != pin && !running && (restoring ? complete == nil : complete != nil) {
                    Label(restoring
                          ? "The branch changed. Restore still uses the version shown above."
                          : "The branch now shows a different version. Check the version before restoring.",
                          systemImage: "exclamationmark.triangle")
                        .font(.callout).fixedSize(horizontal: false, vertical: true)
                }
            }
            if complete != nil {
                Text(restoring
                     ? "Astra restored this version in a new folder and checked the contents."
                     : "A fresh reader checked the published data against your folder. Your original is still on this Mac. Test a restore before freeing space.")
                    .fixedSize(horizontal: false, vertical: true)
            } else if running {
                HStack {
                    ProgressView().controlSize(.small)
                    if let progress {
                        Text("\(progress.title) · \(progress.files) \(progress.files == 1 ? "file" : "files") · \(fileBytes(progress.bytes))")
                            .monospacedDigit()
                    } else { Text(model.busy ?? "Working…") }
                }
            } else if published != nil {
                Text("Retry reads back this published version without uploading the folder again.")
                    .fixedSize(horizontal: false, vertical: true)
                    .font(.callout).foregroundStyle(.secondary)
            } else {
                Text(restoring
                     ? "Restores the entire folder at this version, including hidden files. Choose a new name. Existing folders are left alone."
                     : plan == nil
                        ? "Review scans your source without uploading it. Stop builds first. Hidden files such as .env, .git and .npmrc are included."
                        : "Copy publishes all files, including hidden ones, in one version. Verification reads the data back. Keep your original.")
                    .fixedSize(horizontal: false, vertical: true)
                    .font(.callout).foregroundStyle(.secondary)
            }
            if let issue {
                Label(issue, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                if complete != nil {
                    if restoring, let local {
                        Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([local]) }
                    } else {
                        Button(complete?.commit == model.tree?.commit ? "View Folder" : "View Latest Folder") {
                            model.navigate(path)
                            model.sheet = nil
                        }
                            .disabled(!model.entries.contains { $0.path == path && $0.isFolder })
                    }
                    Spacer()
                    Button("Done") { model.sheet = nil }.keyboardShortcut(.defaultAction)
                } else {
                    Button(published == nil ? "Cancel" : "Close") { model.sheet = nil }
                        .keyboardShortcut(.cancelAction).disabled(running)
                    if plan != nil && published == nil {
                        Button("Edit Path") { plan = nil; issue = nil }.disabled(running)
                    }
                    Spacer()
                    Button(command) { Task { await perform() } }
                        .keyboardShortcut(.defaultAction)
                        .disabled(local == nil || !validPath(path) || model.locked || (restoring && restoreRevision == nil) ||
                                  (!restoring && published == nil && !model.canCopyFolder))
                }
            }
        }
        .padding(24).frame(width: 530)
        .interactiveDismissDisabled(running)
    }

    private func choose() {
        guard !running, published == nil else { return }
        let panel: NSSavePanel
        if restoring {
            let destination = NSSavePanel()
            destination.title = "Choose a new folder name"
            destination.nameFieldStringValue = (path as NSString).lastPathComponent
            destination.message = "Astra creates this folder. Choose a name that doesn’t exist yet."
            panel = destination
        } else {
            let picker = NSOpenPanel()
            picker.title = "Choose a folder to copy"
            picker.canChooseFiles = false
            picker.canChooseDirectories = true
            picker.allowsMultipleSelection = false
            picker.resolvesAliases = false
            picker.treatsFilePackagesAsDirectories = true
            panel = picker
        }
        panel.prompt = "Choose"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        local = url
        if !restoring {
            path = model.folder.isEmpty ? url.lastPathComponent : model.folder + "/" + url.lastPathComponent
        }
        plan = nil
        issue = nil
    }

    @MainActor private func perform() async {
        guard let client = model.folderClient, let local, let pin = selectedRevision, !model.locked,
              validPath(path), restoring || published != nil || model.canCopyFolder else { return }
        issue = nil
        let id = UUID()
        operation = id
        progress = nil
        model.busy = restoring ? "Restoring folder…" : published != nil ? "Verifying published copy…" :
            plan == nil ? "Scanning folder…" : "Copying and verifying…"
        let update: @Sendable (FolderProgress) -> Void = { value in
            Task { @MainActor in if operation == id { progress = value } }
        }
        let refresh = !restoring && plan != nil
        do {
            if restoring {
                complete = try await client.run(.restore(destination: local, revision: pin), path: path, progress: update)
            } else if let plan {
                if published == nil {
                    published = try await client.run(.copy(source: local, branch: model.branch, plan: plan),
                                                     path: path, progress: update)
                }
                guard let copy = published, let revision = copy.commit, plan.matches(copy) else {
                    throw AstraError("The published receipt could not be confirmed. Keep your local copy.")
                }
                let checked = try await client.run(.verify(source: local, revision: revision), path: path, progress: update)
                guard checked.matches(plan) && checked.commit == revision else {
                    throw AstraError("The published copy differs from the reviewed folder. Keep your local copy.")
                }
                complete = checked
            } else {
                plan = try await client.run(.plan(source: local, branch: model.branch), path: path, progress: update)
            }
        } catch {
            issue = published != nil ? "Published, verification incomplete. Keep your local copy. \(error.localizedDescription)" :
                error.localizedDescription
            if published == nil { plan = nil }
        }
        model.busy = nil
        if refresh { await model.changeBranch() }
        operation = nil
    }
}
