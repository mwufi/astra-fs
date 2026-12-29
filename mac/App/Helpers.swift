import AppKit
import Foundation
import Security

// Only store display addresses here. Keychain keeps a distinct secret per origin.
struct SavedGateways {
    var defaults = UserDefaults.standard

    private func normalized(_ address: String) -> String? {
        guard let url = try? SessionOrigin.validated(address), url.scheme?.lowercased() == "https" else { return nil }
        return url.absoluteString
    }

    var all: [String] {
        var list = defaults.stringArray(forKey: "origins") ?? []
        if let legacy = defaults.string(forKey: "origin") { list.append(legacy) }
        var seen = Set<String>()
        return list.compactMap(normalized).filter { seen.insert($0).inserted }
    }

    func contains(_ address: String) -> Bool {
        guard let key = normalized(address) else { return false }
        return all.contains(key)
    }

    func update(_ address: String, keep: Bool) {
        guard let key = normalized(address) else { return }
        var list = all.filter { $0 != key }
        if keep { list.insert(key, at: 0) }
        defaults.set(list, forKey: "origins")
        defaults.removeObject(forKey: "origin")
    }
}

enum Credentials {
    private static func key(_ endpoint: URL) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: "dev.astrafs.desktop.workspace",
         kSecAttrAccount as String: endpoint.absoluteString]
    }

    static func save(_ origin: SessionOrigin) throws {
        let query = key(origin.url)
        var data: [String: Any] = [kSecValueData as String: Data(origin.token.utf8)]
        let status = SecItemUpdate(query as CFDictionary, data as CFDictionary)
        if status == errSecSuccess { return }
        data.merge(query) { a, _ in a }
        data[kSecAttrLabel as String] = "Astra FS (\(origin.url.host ?? "workspace"))"
        guard status == errSecItemNotFound, SecItemAdd(data as CFDictionary, nil) == errSecSuccess else {
            throw AstraError("Connected for this session. The Mac could not save this token in Keychain.")
        }
    }

    static func load(_ address: String) throws -> String {
        var query = key(try SessionOrigin.validated(address))
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess, let data = item as? Data,
              let token = String(data: data, encoding: .utf8) else { throw AstraError("Could not open this workspace token in Keychain.") }
        return token
    }

    static func remove(_ url: URL) throws {
        let status = SecItemDelete(key(url) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw AstraError("Keychain could not remove the saved token.")
        }
    }

    static func read(_ url: URL) throws -> String {
        let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw AstraError("Cannot read that token file.") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(),
              info.st_mode & 0o077 == 0, info.st_size <= 256,
              let data = try handle.read(upToCount: 257), let token = String(data: data, encoding: .utf8) else {
            throw AstraError("Choose a private token file owned by this user, with permissions 600 or 400.")
        }
        return token.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

struct DriveStatus: Decodable, Sendable, Equatable {
    let path: String
    let ref: String
    let commit: String
    let writable: Bool
    let pending: Int
    let conflicts: Int
    let retrying: Bool
    let busy: Bool
    let ejecting: Bool?
    let draining: Bool?
    let received: Int64
    let favorite: String?

    var disconnecting: Bool { busy || ejecting == true || draining == true }

    var favoriteWarning: String? {
        guard !disconnecting else { return nil }
        switch favorite {
        case nil, "clear": return nil  // Older helpers omit this field.
        case "outside":
            return writable
                ? "Items beside the disk in your Astra FS Favorite stay on this Mac. Save inside the “Astra FS” or “Files” disk to sync."
                : "Items beside the disk in your Astra FS Favorite stay on this Mac. This drive is read-only."
        default:
            return "Astra FS can’t check for items beside the disk. Only items inside the disk belong to this workspace."
        }
    }

    var summary: String {
        if busy { return "Close files to eject" }
        if ejecting == true { return "Ejecting in macOS…" }
        if draining == true { return pending > 0 ? "Finishing saves…" : "Disconnecting…" }
        if retrying { return pending > 0 ? "Retrying · \(pending) saved locally" : "Reconnecting…" }
        if pending > 0 { return "Syncing \(pending) \(pending == 1 ? "file" : "files")" }
        if conflicts > 0 { return "\(conflicts) conflict \(conflicts == 1 ? "copy" : "copies")" }
        if favoriteWarning != nil { return favorite == "outside" ? "Outside drive" : "Check Favorite" }
        if !writable { return "Read only" }
        return "Synced"
    }
}

// Exit 2 is the drive helper's durable-journal recovery path, reached only
// after the volume has detached. Other unexpected exits prove no such thing.
enum DriveExit {
    case clean, pending, unknown
    static let unknownWarning = "The Finder helper stopped unexpectedly. Astra FS cannot confirm ejection and won’t mount another drive in this session. You can still use the app and offline folders. Check that the old volume is gone before reconnecting."

    init(status: Int32, reason: Process.TerminationReason) {
        switch (reason, status) {
        case (.exit, 0): self = .clean
        case (.exit, 2): self = .pending
        default: self = .unknown
        }
    }

    var warning: String? {
        switch self {
        case .clean: return nil
        case .pending:
            return "The Finder drive ejected before all saves were confirmed. Reopen the drive on the same workspace and branch with the same credential to retry. Keep the local changes folder intact."
        case .unknown: return Self.unknownWarning
        }
    }
}

protocol DriveConnection: AnyObject {
    var driveExit: DriveExit? { get }
    func stop()
}

final class StopRequest: @unchecked Sendable {
    private let lock = NSLock()
    private var requested = false

    func once(_ request: () -> Void) {
        let first = lock.withLock {
            if requested { return false }
            requested = true
            return true
        }
        if first { request() }
    }
}

// A blocked filesystem call cannot be cancelled reliably. Bound the caller's
// wait and allow at most one lookup until the worker actually returns.
final class DriveShortcutVerifier: @unchecked Sendable {
    private let lock = NSLock()
    private var active: UUID?
    private var reply: CheckedContinuation<Bool, Never>?

    func verify(timeout: TimeInterval = 2, _ lookup: @escaping @Sendable () -> Bool) async -> Bool {
        let id = UUID()
        return await withCheckedContinuation { continuation in
            let accepted = lock.withLock {
                guard active == nil else { return false }
                active = id
                reply = continuation
                return true
            }
            guard accepted else { return continuation.resume(returning: false) }
            DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + timeout) {
                self.finish(id, result: false, exited: false)
            }
            DispatchQueue.global(qos: .utility).async {
                self.finish(id, result: lookup(), exited: true)
            }
        }
    }

    private func finish(_ id: UUID, result: Bool, exited: Bool) {
        let continuation = lock.withLock { () -> CheckedContinuation<Bool, Never>? in
            guard active == id else { return nil }
            if exited { active = nil }
            defer { reply = nil }
            return reply
        }
        continuation?.resume(returning: result)
    }
}

final class Companion: DriveConnection, @unchecked Sendable {
    let process = Process()
    private let input = Pipe()
    private let output = Pipe()
    private var buffered = Data()
    private let local: Bool
    private let stopping = StopRequest()

    var driveExit: DriveExit? {
        guard !process.isRunning else { return nil }
        return DriveExit(status: process.terminationStatus, reason: process.terminationReason)
    }

    static var workspace: URL? {
        Bundle.main.url(forResource: "local", withExtension: "py", subdirectory: "Workspace")
    }

    static var r2: URL? {
        Bundle.main.url(forResource: "r2", withExtension: "py", subdirectory: "Workspace")
    }

    static var finder: URL? {
        let file = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/astra-finder")
        return FileManager.default.isExecutableFile(atPath: file.path) ? file : nil
    }

    static var home: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Astra FS/Local", isDirectory: true)
    }

    private(set) var python: URL?

    static func supportedPython(candidates: [String] = [
        "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
    ]) async -> URL? {
        await Task.detached(priority: .userInitiated) {
            for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
                let probe = Process()
                probe.executableURL = URL(fileURLWithPath: path)
                probe.environment = ["PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"]
                probe.arguments = ["-IB", "-c", "import sys, sqlite3; sys.exit(sys.version_info < (3, 10))"]
                probe.standardInput = FileHandle.nullDevice
                probe.standardOutput = FileHandle.nullDevice
                probe.standardError = FileHandle.nullDevice
                do { try probe.run() } catch { continue }
                let deadline = ContinuousClock.now + .seconds(4)
                while probe.isRunning && ContinuousClock.now < deadline && !Task.isCancelled {
                    try? await Task.sleep(for: .milliseconds(25))
                }
                if probe.isRunning {
                    probe.terminate()
                    continue
                }
                if probe.terminationStatus == 0 { return probe.executableURL }
            }
            return nil
        }.value
    }

    init(local: Bool) { self.local = local }

    // The folder watcher sends best-effort wakeups only after startup. Its
    // descriptor may outlive the child while macOS drains queued callbacks.
    func changeSignal() -> FileHandle? {
        let source = input.fileHandleForWriting.fileDescriptor
        let fd = fcntl(source, F_DUPFD_CLOEXEC, 0)
        guard fd >= 0 else { return nil }
        let flags = fcntl(fd, F_GETFL)
        guard flags >= 0, fcntl(fd, F_SETNOSIGPIPE, 1) == 0,
              fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 else {
            close(fd)
            return nil
        }
        return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    func start(_ executable: URL, _ arguments: [String], token: String? = nil,
               failure: String? = nil, configuration: Data? = nil) async throws -> Data {
        process.executableURL = executable
        process.arguments = arguments
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.environment = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin",
                               "TMPDIR": NSTemporaryDirectory(), "LANG": "en_US.UTF-8"]
        try process.run()
        if let configuration {
            // Keep stdin open for the lifetime of the local server.
            try input.fileHandleForWriting.write(contentsOf: configuration)
        }
        if let token {
            try input.fileHandleForWriting.write(contentsOf: Data((token + "\n").utf8))
            try input.fileHandleForWriting.close()
        }
        let startupError = failure ?? (local
            ? "Could not start the local workspace. Check that Python 3.10 or later is installed and no other copy is using it."
            : "Finder could not mount Astra FS. Check the connection and close any previous Astra FS drive.")
        let outputFile = output.fileHandleForReading
        do {
            let data = try await Task.detached(priority: .userInitiated) {
                var buffer = Data()
                let end = ProcessInfo.processInfo.systemUptime + 45
                while buffer.count < 8192 && ProcessInfo.processInfo.systemUptime < end {
                    var event = pollfd(fd: outputFile.fileDescriptor, events: Int16(POLLIN), revents: 0)
                    if poll(&event, 1, 400) > 0 {
                        // FileHandle.read(upToCount:) can wait for a full buffer on a live pipe.
                        var bytes = [UInt8](repeating: 0, count: 8192)
                        let count = Darwin.read(outputFile.fileDescriptor, &bytes, bytes.count)
                        if count < 0 && errno == EINTR { continue }
                        guard count > 0 else { break }
                        buffer.append(contentsOf: bytes.prefix(count))
                        if let index = buffer.firstIndex(of: 10) {
                            return (buffer.subdata(in: 0..<index), Data(buffer.dropFirst(index + 1)))
                        }
                    }
                }
                throw AstraError(startupError)
            }.value
            // A fast helper can finish its first sync in the same pipe read.
            buffered = data.1
            return data.0
        } catch {
            stop()
            throw error
        }
    }

    func openLocal(at home: URL = Companion.home) async throws -> SessionOrigin {
        guard let script = Self.workspace, let python = await Self.supportedPython() else {
            throw AstraError("Local workspaces require this app’s workspace package and Python 3.10+ with SQLite from python.org or Homebrew. Cloud connections work without Python.")
        }
        self.python = python
        struct Ready: Decodable { let port: Int }
        let data = try await start(python, ["-I", "-B", script.path, "--home", home.path])
        let ready = try JSONDecoder().decode(Ready.self, from: data)
        let token = try Credentials.read(home.appendingPathComponent("access/agent.token"))
        return try SessionOrigin(address: "http://127.0.0.1:\(ready.port)", token: token)
    }

    func openR2(_ location: R2Location, secret: R2Secret, initialize: Bool,
                home: URL? = nil) async throws -> SessionOrigin {
        guard let script = Self.r2, let python = await Self.supportedPython() else {
            throw AstraError("Install Astra FS with R2 support and Python 3.10+ with SQLite from python.org or Homebrew.")
        }
        self.python = python
        let root = home ?? location.home
        struct Ready: Decodable { let port: Int?; let error: String? }
        let data = try await start(python, ["-ISB", script.path, "--home", root.path, "--report-reads"],
                                   failure: "Couldn’t start R2. Check the network and reconnect without creating a new workspace.",
                                   configuration: secret.request(location, initialize: initialize))
        let reply = try JSONDecoder().decode(Ready.self, from: data)
        if let problem = reply.error { throw AstraError(problem) }
        guard let port = reply.port, (1...65535).contains(port) else { throw AstraError("Invalid R2 startup reply.") }
        let token = try Credentials.read(root.appendingPathComponent("access/agent.token"))
        return try SessionOrigin(address: "http://127.0.0.1:\(port)", token: token)
    }

    private static var sidebar: URL {
        let base = NSHomeDirectory()
        let support = URL(fileURLWithPath: base.hasPrefix("/tmp/") ? "/private" + base : base, isDirectory: true)
        return support.appendingPathComponent(".astra-fs/Sidebar/Astra FS", isDirectory: true)
    }

    static func isDriveShortcut(_ url: URL) -> Bool {
        isDriveShortcut(url, in: sidebar)
    }

    static func isDriveShortcut(_ url: URL, in sidebar: URL) -> Bool {
        let name = "Connect to Astra FS.astradrive"
        let action = sidebar.appendingPathComponent("Files", isDirectory: true).appendingPathComponent(name, isDirectory: false)
        let old = sidebar.appendingPathComponent(name, isDirectory: false)
        guard url.isFileURL, url.baseURL == nil,
              [action, old].contains(where: { url.absoluteString.utf8.elementsEqual($0.absoluteString.utf8) })
        else { return false }
        // drive.py holds an exclusive lease on Sidebar for the full session,
        // including the period when a draining mount vanishes from getfsstat.
        // Take the shared lease before traversing either possible mountpoint.
        let lease = open(sidebar.deletingLastPathComponent().path,
                         O_RDONLY | O_DIRECTORY | O_NONBLOCK | O_NOFOLLOW_ANY | O_CLOEXEC)
        guard lease >= 0 else { return false }
        defer { close(lease) }
        var parent = stat()
        var volume = statfs()
        guard flock(lease, LOCK_SH | LOCK_NB) == 0,
              fstat(lease, &parent) == 0, parent.st_uid == geteuid(), parent.st_mode & 0o777 == 0o700,
              fstatfs(lease, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else { return false }
        let relative = url == action ? "Astra FS/Files/" + name : "Astra FS/" + name
        let fd = openat(lease, relative, O_RDONLY | O_NONBLOCK | O_NOFOLLOW_ANY | O_CLOEXEC)
        guard fd >= 0 else { return false }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        let bytes = Data(#"{"action":"connect","v":1}"#.utf8)
        var info = stat()
        guard fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0,
              fstat(fd, &info) == 0, info.st_dev == parent.st_dev, info.st_uid == geteuid(), info.st_nlink == 1,
              info.st_mode & S_IFMT == S_IFREG, info.st_mode & 0o777 == 0o600,
              info.st_size == bytes.count else { return false }
        return (try? file.read(upToCount: bytes.count + 1)) == bytes
    }

    func prepareSidebar(native: Bool = false) async throws -> URL {
        guard let finder = Self.finder else { throw AstraError("No Finder helper is installed.") }
        struct Folder: Decodable { let path: String }
        do {
            let data = try await start(finder, [native ? "--prepare-drive" : "--prepare-sidebar"])
            let folder = try JSONDecoder().decode(Folder.self, from: data)
            let expected = Self.sidebar
            guard folder.path == expected.path else { throw AstraError("Unexpected Finder folder.") }
            return expected
        } catch {
            throw AstraError("Astra FS could not prepare the Finder drive. Wait for any earlier drive to eject. In the Astra FS Favorite, move any local items beside the disk or offline Files folder to a safe location.")
        }
    }

    func mountDrive(_ origin: SessionOrigin, ref: String, personal: Bool) async throws -> (URL, DriveStatus) {
        guard validBranch(ref) || validID(ref),
              let script = Bundle.main.url(forResource: "drive", withExtension: "py", subdirectory: "Drive"),
              let python = await Self.supportedPython() else {
            throw AstraError("The Finder drive needs the full app and Python 3.10+ with SQLite from python.org or Homebrew.")
        }
        let favorite = try await Companion(local: false).prepareSidebar(native: true)
        let folder = favorite.appendingPathComponent("Files", isDirectory: true)
        var arguments = ["-IB", script.path, "--origin", origin.url.absoluteString, "--ref", ref]
        if personal { arguments.append("--personal") }
        let data = try await start(python, arguments, token: origin.token)
        guard let first = try? decodeDrive(data, ref: ref), first.path == folder.path else {
            stop()
            throw AstraError("The Finder drive did not match this workspace.")
        }
        return (folder, first)
    }

    private func decodeDrive(_ line: Data, ref: String) throws -> DriveStatus {
        let state = try JSONDecoder().decode(DriveStatus.self, from: line)
        guard state.path == Self.sidebar.appendingPathComponent("Files", isDirectory: true).path,
              state.ref == ref, validID(state.commit),
              !validID(ref) || (ref == state.commit && !state.writable),
              state.pending >= 0, state.conflicts >= 0, state.received >= 0 else {
            throw AstraError("Unexpected Finder drive status.")
        }
        return state
    }

    // Status stays on the private stdout pipe. The helper never writes its
    // address, paths, or credentials into a shared status file.
    func updates(for ref: String) -> AsyncStream<DriveStatus> {
        messages { [self] line in try decodeDrive(line, ref: ref) }
    }

    func messages<T: Sendable>(_ decode: @escaping @Sendable (Data) throws -> T) -> AsyncStream<T> {
        AsyncStream(bufferingPolicy: .bufferingNewest(1)) { stream in
            let reader = Task.detached { [self] in
                defer { stream.finish() }
                do {
                    var line = Data()
                    func consume(_ byte: UInt8) throws {
                        if byte == 10 {
                            stream.yield(try decode(line))
                            line.removeAll(keepingCapacity: true)
                        } else {
                            guard line.count < 8192 else { throw AstraError("Invalid sync status.") }
                            line.append(byte)
                        }
                    }
                    for byte in buffered { try consume(byte) }
                    for try await byte in output.fileHandleForReading.bytes {
                        guard !Task.isCancelled else { return }
                        try consume(byte)
                    }
                } catch {
                    if !Task.isCancelled { stop() }
                }
            }
            stream.onTermination = { _ in reader.cancel() }
        }
    }

    #if ASTRA_FINDER_TEST
    // Retain coverage for the standalone WebDAV compatibility test only.
    func mount(_ origin: SessionOrigin, commit: String) async throws -> URL {
        guard let finder = Self.finder, validID(commit) else { throw AstraError("No Finder helper is installed.") }
        struct Mount: Decodable { let path: String; let commit: String }
        let data = try await start(finder, [origin.url.absoluteString, commit, "--safe-previews"], token: origin.token)
        let mount = try JSONDecoder().decode(Mount.self, from: data)
        let name = (mount.path as NSString).lastPathComponent
        let expected = Self.sidebar.appendingPathComponent(name, isDirectory: true)
        guard mount.commit == commit, mount.path == expected.path,
              let id = UUID(uuidString: String(name.dropFirst(6))), name == "Drive-" + id.uuidString else {
            stop()
            throw AstraError("Unexpected volume identity.")
        }
        return expected
    }
    #endif

    func stop() {
        stopping.once {
            try? input.fileHandleForWriting.close()
            if !local && process.isRunning { process.terminate() }
        }
    }

    deinit { stop() }
}

func clipboard(_ value: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(value, forType: .string)
}

struct LocalAgent {
    let home: URL
    let python: URL
    let client: URL
}

func agentCommands(url: URL, commit: String, branch: String?, local: LocalAgent?) -> String {
    func quoted(_ value: String) -> String { "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'" }
    // The shell might still contain credentials and a branch for a different workspace.
    var commands = ["unset ASTRA_TOKEN_FILE ASTRA_BRANCH",
                    "export ASTRA_URL=\(quoted(url.absoluteString))",
                    "export ASTRA_PIN=\(quoted(commit))"]
    if let branch { commands.append("export ASTRA_BRANCH=\(quoted(branch))") }
    if let local {
        let name = branch == nil ? "viewer.token" : "agent.token"
        let file = local.home.appendingPathComponent("access").appendingPathComponent(name)
        commands.append("export ASTRA_TOKEN_FILE=\(quoted(file.path))")
        commands.append("\(quoted(local.python.path)) -I -B \(quoted(local.client.path)) ls --ref \"$ASTRA_PIN\"")
    }
    return commands.joined(separator: " &&\n")
}

func fileBytes(_ value: Int64) -> String {
    ByteCountFormatter.string(fromByteCount: value, countStyle: .file)
}
