import AppKit
import FileProvider
import SwiftUI

struct Location: Identifiable, Sendable {
    let id: String
    let name: String
    let enabled: Bool
    let paused: Bool

    static func label(_ raw: String) throws -> String {
        let name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, !name.hasPrefix("."), name.utf8.count <= 80,
              !name.contains("astra_v1_"),
              !name.utf8.contains(47), !name.utf8.contains(58),
              name.unicodeScalars.allSatisfy({ !CharacterSet.controlCharacters.contains($0) })
        else { throw AstraError("Enter a short Finder name without slashes, colons or access tokens.") }
        return name
    }

    static func all() async throws -> [Self] {
        let domains = try await NSFileProviderManager.domains()
        return domains.compactMap { value -> Self? in
            let id = value.identifier.rawValue
            guard UUID(uuidString: id)?.uuidString == id else { return nil }
            return Self(id: id, name: value.displayName, enabled: value.userEnabled, paused: value.isDisconnected)
        }.sorted { $0.name.localizedStandardCompare($1.name) == .orderedAscending }
    }

    static func connect(_ name: String, address: String, branch: String, token: String) async throws -> String {
        let label = try label(name)
        guard try await !all().contains(where: { $0.name.localizedCaseInsensitiveCompare(label) == .orderedSame })
        else { throw AstraError("Use a different name for this location.") }
        let store = try AstraDomainStore.shared()
        let origin = try SessionOrigin(address: address, token: token)
        let account = try await store.prepare(origin, branch: branch)
        let domain = NSFileProviderDomain(identifier: .init(account.id), displayName: label)
        domain.supportsSyncingTrash = false
        do {
            try Task.checkCancellation()
            try await NSFileProviderManager.add(domain)
        } catch {
            // A lost acknowledgement must not orphan an installed domain.
            if let remaining = try? await all(), !remaining.contains(where: { $0.id == account.id }) {
                try await store.afterRemoval(account.id)
            }
            throw error
        }
        if !account.access.writable(branch) { return "Added a read-only location." }
        return account.access.subtree == nil ? "Added a writable location." : "Added a location with writes limited to the granted folder."
    }

    private var domain: NSFileProviderDomain { .init(identifier: .init(id), displayName: name) }

    private func manager() throws -> NSFileProviderManager {
        guard let manager = NSFileProviderManager(for: domain) else { throw AstraError("Cannot find this location.") }
        return manager
    }

    func folder() async throws -> URL {
        try await manager().getUserVisibleURL(for: .rootContainer)
    }

    func refresh() async throws {
        try await manager().signalEnumerator(for: .workingSet)
    }

    func toggle() async throws {
        let manager = try manager()
        if paused {
            try await manager.reconnect()
            try await manager.signalEnumerator(for: .workingSet)
        } else {
            try await manager.waitForChanges(below: .rootContainer)
            try await manager.disconnect(reason: "Paused in Astra Locations", options: [.temporary])
        }
    }

    func remove() async throws -> URL? {
        guard !paused, enabled else { throw AstraError("Resume this location and finish syncing before removing it.") }
        let manager = try manager()
        try await manager.waitForChanges(below: .rootContainer)
        let store = try AstraDomainStore.shared()
        let kept = try await NSFileProviderManager.remove(domain, mode: .preserveDownloadedUserData)
        do { try await store.afterRemoval(id) }
        catch { throw AstraError("The location was removed, but local connection data may remain. Revoke its grant at the gateway.") }
        return kept
    }
}

@main
struct AstraLocations: App {
    var body: some Scene {
        Window("Astra Locations", id: "locations") {
            LocationsView()
        }
        .windowResizability(.contentSize)
    }
}

private struct LocationsView: View {
    @State private var name = "Astra FS"
    @State private var server = ""
    @State private var branch = "main"
    @State private var token = ""
    @State private var locations: [Location] = []
    @State private var notice = ""
    @State private var busy = false
    @State private var failed = false
    @State private var removing: Location?

    private func perform(_ action: @escaping @MainActor () async throws -> String) {
        guard !busy else { return }
        busy = true
        failed = false
        notice = ""
        Task {
            defer { busy = false }
            do {
                notice = try await action()
                locations = try await Location.all()
            } catch {
                failed = true
                notice = (error as? AstraError)?.localizedDescription ??
                    "Could not complete the request. Check that the extension is enabled, the gateway is available and the Mac is unlocked."
                if let list = try? await Location.all() { locations = list }
            }
        }
    }

    private func row(_ value: Location) -> some View {
        HStack(spacing: 12) {
            Image(systemName: "externaldrive.fill").font(.title2).foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 2) {
                Text(value.name).lineLimit(1).truncationMode(.middle)
                Text(!value.enabled ? "Enable in System Settings" : value.paused ? "Paused" : "In Finder")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            Button("Show in Finder") {
                perform {
                    let url = try await value.folder()
                    let scope = url.startAccessingSecurityScopedResource()
                    defer { if scope { url.stopAccessingSecurityScopedResource() } }
                    guard NSWorkspace.shared.open(url) else { throw AstraError("Finder could not open this location.") }
                    return ""
                }
            }.disabled(!value.enabled || value.paused)
            Menu {
                Button("Refresh") { perform { try await value.refresh(); return "Requested the latest changes." } }
                    .disabled(value.paused)
                Button(value.paused ? "Resume" : "Pause") {
                    perform { try await value.toggle(); return value.paused ? "Resumed." : "Paused." }
                }
                Divider()
                Button("Remove from Finder…", role: .destructive) { removing = value }.disabled(value.paused)
            } label: {
                Label("Manage location", systemImage: "ellipsis.circle").labelStyle(.iconOnly)
            }.menuStyle(.borderlessButton).fixedSize().disabled(!value.enabled)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Finder locations").font(.title2.bold())
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                Button { perform { "" } } label: { Image(systemName: "arrow.clockwise") }
                    .help("Reload locations").buttonStyle(.borderless).accessibilityLabel("Reload locations")
            }
            if !locations.isEmpty {
                ScrollView {
                    VStack(spacing: 12) { ForEach(locations) { item in row(item) } }
                }.frame(height: min(165, CGFloat(locations.count) * 48))
            }
            Divider()
            Text("Add a branch").font(.headline)
            Text("Files appear under Locations in Finder. Opening a file can download some or all of it. Changes and deletions sync to everyone on the branch.")
                .fixedSize(horizontal: false, vertical: true).foregroundStyle(.secondary)
            Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 10) {
                GridRow { Text("Name"); TextField("Astra FS", text: $name) }
                GridRow { Text("Gateway"); TextField("https://…", text: $server) }
                GridRow { Text("Branch"); TextField("main", text: $branch) }
                GridRow { Text("Access token"); SecureField("Saved in Keychain on this Mac", text: $token) }
            }.textFieldStyle(.roundedBorder)
            HStack {
                Text(notice).font(.callout).foregroundStyle(failed ? Color.red : Color.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer()
                Button("Add to Finder") {
                    let credential = token
                    token = ""
                    perform { try await Location.connect(name, address: server, branch: branch, token: credential) }
                }
                .buttonStyle(.borderedProminent)
                .disabled(server.isEmpty || name.isEmpty || branch.isEmpty || token.isEmpty)
            }.frame(minHeight: 38)
        }
        .frame(width: 476, alignment: .topLeading)
        .padding(22)
        .disabled(busy)
        .onAppear { perform { "" } }
        .alert("Remove this location?", isPresented: Binding(
            get: { removing != nil }, set: { if !$0 { removing = nil } }
        ), presenting: removing) { value in
            Button("Remove from Finder", role: .destructive) {
                perform {
                    let saved = try await value.remove()
                    if let saved { NSWorkspace.shared.activateFileViewerSelecting([saved]) }
                    return "Removed this connection. The branch remains on the gateway."
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: { value in
            Text("Astra will wait for pending edits, ask macOS to preserve downloaded files and remove “\(value.name)” from Finder. The gateway keeps its history.")
        }
    }
}
