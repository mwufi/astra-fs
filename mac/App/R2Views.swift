import SwiftUI

struct R2SignIn: View {
    @ObservedObject var model: Workspace
    @Binding var editing: Bool
    let hosted: Bool
    @State private var address = ""
    @State private var bucket = ""
    @State private var prefix = "astra"
    @State private var keyID = ""
    @State private var secret = ""
    @State private var remember = true
    @State private var initialize = false
    @State private var forget: R2Location?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            if editing {
                Button { clear() } label: {
                    Label("Back", systemImage: "chevron.left")
                }.buttonStyle(.link).controlSize(.regular)
                Text("Connect Cloudflare R2").font(.title.bold())
                VStack(alignment: .leading, spacing: 5) {
                    Text("R2 account ID or S3 URL").fontWeight(.medium)
                    TextField("Account ID or https://…r2.cloudflarestorage.com", text: $address)
                        .accessibilityLabel("R2 account ID or S3 endpoint")
                }
                HStack {
                    VStack(alignment: .leading, spacing: 5) {
                        Text("Bucket").fontWeight(.medium)
                        TextField("Private bucket", text: $bucket).accessibilityLabel("R2 bucket")
                    }
                    VStack(alignment: .leading, spacing: 5) {
                        Text("Prefix").fontWeight(.medium)
                        TextField("astra", text: $prefix).accessibilityLabel("Astra prefix")
                    }
                }
                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("S3 credentials").fontWeight(.medium)
                        Spacer()
                        Link("Get a key", destination: URL(string: "https://developers.cloudflare.com/r2/api/tokens/")!)
                            .font(.callout)
                    }
                    SecureField("Access Key ID", text: $keyID)
                    SecureField("Secret Access Key", text: $secret)
                }
                VStack(alignment: .leading, spacing: 8) {
                    Toggle("Save this key in my login Keychain", isOn: $remember)
                    Toggle("Create a workspace in an empty prefix", isOn: $initialize)
                }.controlSize(.regular)
                Text(initialize
                     ? "Astra will create an empty branch here. Cloudflare charges may apply."
                     : "Use Object Read & Write access scoped to this bucket. The app connects directly to R2.")
                    .foregroundStyle(.secondary).font(.callout).fixedSize(horizontal: false, vertical: true)
                Button { connect() } label: {
                    Label(initialize ? "Create R2 workspace" : "Connect to R2", systemImage: "lock.icloud")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                .disabled(address.isEmpty || prefix.isEmpty || keyID.isEmpty || secret.isEmpty)
            } else if model.savedR2.isEmpty {
                Button { editing = true } label: {
                    Label("Connect a private R2 bucket…", systemImage: "lock.icloud")
                        .frame(maxWidth: .infinity)
                }
                Text("Astra FS connects directly to Cloudflare with your own R2 key.")
                    .foregroundStyle(.secondary).font(.callout).fixedSize(horizontal: false, vertical: true)
            } else {
                Text("Saved R2 workspaces").font(.headline)
                ForEach(model.savedR2) { item in
                    HStack(spacing: 12) {
                        Image(systemName: "lock.icloud").font(.title2).foregroundStyle(Color.accentColor)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(item.display).font(.headline).lineLimit(1).truncationMode(.middle)
                            Text("R2 account ending in \(item.endpoint.dropFirst(8).prefix(32).suffix(6))")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Open") { Task { await model.connectR2(item) } }.buttonStyle(.borderedProminent)
                            .accessibilityLabel("Open \(item.display)")
                        Menu {
                            Button("Open without mounting") { Task { await model.connectR2(item, skipMount: true) } }
                            Button("Replace key…") {
                                address = item.endpoint
                                bucket = item.bucket
                                prefix = item.prefix
                                editing = true
                            }
                            Divider()
                            Button("Forget this key…", role: .destructive) { forget = item }
                        } label: { Image(systemName: "ellipsis.circle") }
                            .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                            .accessibilityLabel("Manage \(item.display)")
                    }
                    .padding(14).background(.quaternary, in: RoundedRectangle(cornerRadius: 12))
                }
                Button { editing = true } label: {
                    Label("Add R2 workspace", systemImage: "plus")
                }.buttonStyle(.link)
                Text(hosted
                     ? "Saved drives open directly from this Mac, even when you’re signed out of Astra."
                     : "Opening a drive loads its index. Apps request file data as needed.")
                    .foregroundStyle(.secondary).font(.callout).fixedSize(horizontal: false, vertical: true)
            }
        }
        .alert("Forget this R2 key?", isPresented: Binding(get: { forget != nil }, set: { if !$0 { forget = nil } }), presenting: forget) { profile in
            Button("Cancel", role: .cancel) {}
            Button("Forget Key", role: .destructive) { model.forgetR2(profile) }
        } message: { profile in
            Text("This removes the Keychain entry for \(profile.display) on this Mac. Keep a spare key to reconnect. Your bucket and local pending saves stay in place.")
        }
    }

    private func clear() {
        editing = false
        initialize = false
        address = ""
        bucket = ""
        prefix = "astra"
        secret = ""
        keyID = ""
    }

    private func connect() {
        do {
            let item = try R2Location(address: address, bucket: bucket, prefix: prefix)
            let key = try R2Secret(id: keyID, secret: secret)
            let create = initialize
            initialize = false
            Task {
                await model.connectR2(item, secret: key, rememberKey: remember, initialize: create)
                if model.connected { clear() }
            }
        } catch { model.report(error) }
    }
}

struct R2ReadSummary: View {
    let bytes: Int64?
    let openDetails: () -> Void

    var value: String {
        guard let bytes else { return "Unavailable" }
        return bytes == 1 ? "1 byte" : "\(bytes.formatted()) bytes"
    }

    var body: some View {
        Button(action: openDetails) {
            VStack(alignment: .leading, spacing: 3) {
                HStack {
                    Text("Read from R2").fontWeight(.medium)
                    Spacer(minLength: 4)
                    Text(bytes.map(fileBytes) ?? "—").monospacedDigit()
                }.font(.callout)
                Text("All clients since connection").font(.caption).foregroundStyle(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Read from R2")
        .accessibilityValue("\(value), all clients since connection")
        .accessibilityHint("Opens workspace details with data pack and metadata totals.")
        .help(bytes == nil ? "Read totals unavailable. Open workspace details." :
              "\(value) read by this Mac’s helper since connection. Open workspace details for the breakdown.")
    }
}

struct R2TransferMeter: View {
    let counters: R2Traffic

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Text("Read from R2 since connection").fontWeight(.medium)
                Spacer()
                Text(fileBytes(counters.received_bytes)).font(.headline.monospacedDigit())
            }
            Grid(alignment: .leading, horizontalSpacing: 24, verticalSpacing: 5) {
                GridRow {
                    Label("Data packs", systemImage: "doc")
                    Text(fileBytes(counters.pack_bytes)).monospacedDigit()
                }
                GridRow {
                    Label("Metadata", systemImage: "list.bullet")
                    Text(fileBytes(counters.metadata_bytes)).monospacedDigit()
                }
            }.font(.callout)
            Text("\(counters.get_requests) successful reads  ·  \(counters.range_requests) ranged  ·  \(counters.cache_hits) cache hits")
                .font(.callout.monospacedDigit()).fixedSize(horizontal: false, vertical: true)
            Text("Finder, the player and other clients share this total. It includes repeat reads and listings. Adding player bytes can double count data. Excludes uploads, separate folder jobs and network overhead.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct R2Details: View {
    let profile: R2Location
    let counters: R2Traffic?
    @State private var showingAgent = false

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            Label(profile.display, systemImage: "lock.icloud").font(.headline)
            Text("Files live in Cloudflare R2. The helper listens on this Mac. Local agents can connect while Astra FS is open.")
                .fixedSize(horizontal: false, vertical: true)
            if let counters {
                R2TransferMeter(counters: counters)
            } else {
                Text("R2 transfer totals unavailable.").font(.callout).foregroundStyle(.secondary)
            }
            if SavedR2().all.contains(profile) {
                Button("Connect a cloud agent…") { showingAgent = true }
                    .buttonStyle(.link)
                    .popover(isPresented: $showingAgent) {
                        let helper = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/astra-grant")
                        let executable = "'" + helper.path.replacingOccurrences(of: "'", with: "'\\''") + "'"
                        let command = "\(executable) \(profile.id) | ssh HOST 'cd astra-fs && python3 -IB scripts/astra_r2.py -- ls main'"
                        VStack(alignment: .leading, spacing: 12) {
                            Text("Read from a trusted agent").font(.headline)
                            Text("On the Mac, replace HOST with the SSH destination of an agent with Astra FS and its R2 dependencies installed.")
                            Text(command).font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                            Text("The command grants 15 minutes of read access to this whole workspace, including history. It copies no credentials to the clipboard.")
                                .font(.callout).foregroundStyle(.secondary)
                            Button("Copy Command") { clipboard(command); showingAgent = false }
                        }.fixedSize(horizontal: false, vertical: true).padding(18).frame(width: 360)
                    }
            }
        }
    }
}
