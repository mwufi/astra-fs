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
    @State private var showingDetails = false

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
        if running && issue == nil {
            if restoring { return "Restoring…" }
            if published != nil { return "Verifying…" }
            return plan == nil ? "Reviewing…" : "Copying…"
        }
        if restoring { return issue == nil ? "Restore Folder" : "Retry Restore" }
        if published != nil { return "Retry Verification" }
        if plan == nil { return issue == nil ? "Review Folder" : "Review Again" }
        return "Copy and Verify"
    }
    private var title: String {
        if complete != nil { return restoring ? "Folder restored" : "Folder contents verified" }
        if published != nil { return issue == nil ? "Verifying folder" : "Verification incomplete" }
        return restoring ? "Restore folder to Mac" : "Copy folder to workspace"
    }

    private var guidance: String {
        if complete != nil {
            return restoring
                ? "Astra checked the restored file contents. Compare the files, permissions and Mac metadata with your original before deleting anything."
                : "File contents, names, basic permissions and symbolic link targets matched. Your original is still on this Mac. Restore a copy and compare it before freeing space."
        }
        if published != nil {
            return "Keep your original. Retry compares it with this published version without uploading again."
        }
        if restoring {
            return "Astra restores hidden files too and never replaces an existing folder. Hard links become separate files. Finder tags and quarantine information aren’t restored."
        }
        if issue != nil {
            return "Your original is still on this Mac. Fix the issue and review again, or choose another folder."
        }
        if plan == nil {
            return "Review scans the folder without uploading it. Pause changes and check hidden files such as .env, .git and .npmrc. The copy includes them."
        }
        return "Astra keeps your original and reads back the saved version to verify it. Finder tags, quarantine information and other extended attributes aren’t copied."
    }

    private var blockedReason: String? {
        guard !running, complete == nil, local != nil else { return nil }
        if !validPath(path) { return "Enter a relative workspace path such as Projects/demo." }
        if model.locked { return "Wait for the current operation to finish." }
        if !model.connected || selectedRevision == nil { return "Reconnect to the workspace to continue." }
        if !restoring && published == nil && !model.canCopyFolder {
            if model.driveClosing { return "Wait for the Finder drive to finish ejecting." }
            if (model.drive?.pending ?? 0) > 0 { return "Wait for Finder changes to finish saving." }
            return "Choose a writable workspace folder on the current branch."
        }
        return nil
    }

    private var canSubmit: Bool {
        !running && complete == nil && local != nil && blockedReason == nil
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
                        Button(issue == nil ? "Choose…" : "Choose Another…") { choose() }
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
                    Text("\(details.links) \(details.links == 1 ? "symlink" : "symlinks")")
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
            if running && complete == nil && issue == nil {
                HStack {
                    ProgressView().controlSize(.small)
                    if let progress {
                        Text("\(progress.title) · \(progress.files) \(progress.files == 1 ? "file" : "files") · \(fileBytes(progress.bytes))")
                            .monospacedDigit()
                    } else { Text(model.busy ?? "Working…") }
                }
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    Text(guidance)
                        .fixedSize(horizontal: false, vertical: true)
                        .foregroundStyle(complete == nil ? Color.secondary : Color.primary)
                    Button("What Astra checks and leaves out") { showingDetails = true }
                        .buttonStyle(.link)
                        .popover(isPresented: $showingDetails) { FolderCopyDetails() }
                }.font(.callout)
            }
            if let blockedReason {
                Label(blockedReason, systemImage: "info.circle")
                    .font(.callout).fixedSize(horizontal: false, vertical: true)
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
                            .disabled(running || !model.entries.contains { $0.path == path && $0.isFolder })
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
                        .disabled(!canSubmit)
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
        guard canSubmit, let local, let pin = selectedRevision else { return }
        guard let client = model.folderClient else {
            if published == nil { plan = nil }
            issue = "Reconnect to the workspace to use folder tools."
            return
        }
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
            issue = error.localizedDescription
            if published == nil { plan = nil }
        }
        model.busy = nil
        if refresh { await model.changeBranch() }
        operation = nil
    }
}

private struct FolderCopyDetails: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            section("Verified contents",
                    "Astra compares file data, names, permission bits for files and folders, and symbolic link targets. Ownership and timestamps aren’t verified.")
            section("Links",
                    "Symbolic links must be relative and stay inside the folder. All names for a hard-linked file must be inside the folder too. They restore as separate copies.")
            section("Mac metadata",
                    "Astra won’t copy folders with resource forks or access control lists (ACLs). It accepts files with Finder tags or quarantine information, but leaves out these and other extended attributes. Keep a separate backup if you need them.")
        }.padding(18).frame(width: 370)
    }

    private func section(_ title: String, _ detail: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.headline)
            Text(detail).font(.callout).fixedSize(horizontal: false, vertical: true)
        }
    }
}
