import AppKit
import Foundation
import Security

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
            throw AstraError("The Mac could not save this token in Keychain. Reconnect without remembering it.")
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

final class Companion: @unchecked Sendable {
    let process = Process()
    private let input = Pipe()
    private let output = Pipe()
    private let local: Bool

    static var workspace: URL? {
        Bundle.main.url(forResource: "local", withExtension: "py", subdirectory: "Workspace")
    }

    static var finder: URL? {
        let file = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/astra-finder")
        return FileManager.default.isExecutableFile(atPath: file.path) ? file : nil
    }

    static var home: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Astra FS/Local", isDirectory: true)
    }

    static var python: URL? {
        let candidates = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                          "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"]
        return candidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) })
            .map { URL(fileURLWithPath: $0) }
    }

    init(local: Bool) { self.local = local }

    private func start(_ executable: URL, _ arguments: [String], token: String? = nil) async throws -> Data {
        process.executableURL = executable
        process.arguments = arguments
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.environment = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin",
                               "TMPDIR": NSTemporaryDirectory(), "LANG": "en_US.UTF-8"]
        try process.run()
        if let token {
            try input.fileHandleForWriting.write(contentsOf: Data((token + "\n").utf8))
            try input.fileHandleForWriting.close()
        }
        let startupError = local
            ? "Could not start the local workspace. Check that Python 3.10 or later is installed and no other copy is using it."
            : "Finder could not mount this snapshot. Check the network and use the browser inside Astra FS."
        let outputFile = output.fileHandleForReading
        do {
            return try await Task.detached(priority: .userInitiated) {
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
                        if let index = buffer.firstIndex(of: 10) { return buffer.subdata(in: 0..<index) }
                    }
                }
                throw AstraError(startupError)
            }.value
        } catch {
            stop()
            throw error
        }
    }

    func openLocal(at home: URL = Companion.home) async throws -> SessionOrigin {
        guard let python = Self.python, let script = Self.workspace else {
            throw AstraError("Local workspaces require this app’s workspace package and Python 3.10+ from python.org or Homebrew. Cloud connections work without Python.")
        }
        struct Ready: Decodable { let port: Int }
        let data = try await start(python, ["-I", "-B", script.path, "--home", home.path])
        let ready = try JSONDecoder().decode(Ready.self, from: data)
        let token = try Credentials.read(home.appendingPathComponent("access/agent.token"))
        return try SessionOrigin(address: "http://127.0.0.1:\(ready.port)", token: token)
    }

    func mount(_ origin: SessionOrigin, commit: String) async throws -> URL {
        guard let finder = Self.finder, validID(commit) else { throw AstraError("No Finder helper is installed.") }
        struct Mount: Decodable { let path: String; let commit: String }
        let data = try await start(finder, [origin.url.absoluteString, commit, "--safe-previews"], token: origin.token)
        let mount = try JSONDecoder().decode(Mount.self, from: data)
        guard mount.commit == commit, mount.path.hasPrefix("/") else { throw AstraError("Unexpected volume identity.") }
        return URL(fileURLWithPath: mount.path, isDirectory: true)
    }

    func stop() {
        try? input.fileHandleForWriting.close()
        if !local && process.isRunning { process.terminate() }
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
