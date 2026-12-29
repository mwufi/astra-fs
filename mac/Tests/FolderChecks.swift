import Foundation

// The Python test creates a fresh home, workspace bundle and disposable branch.
// No test opens Keychain or contacts a cloud provider.
private struct Failure: Error, CustomStringConvertible {
    let description: String
    init(_ name: String, line: Int = #line) { description = "Line \(line) failed \(name)" }
}

private func check(_ passed: Bool, _ name: String, line: Int = #line) throws {
    if !passed { throw Failure(name, line: line) }
}

private func rejected(_ label: String, containing text: String = "", line: Int = #line,
                      _ body: () async throws -> Void) async throws {
    do { try await body() }
    catch let error as AstraError {
        let message = error.localizedDescription
        try check(!message.contains(NSHomeDirectory()) && !message.contains("ephemeral-secret"),
                  "private details in error", line: line)
        try check(text.isEmpty || message.contains(text), "wrong error for " + label, line: line)
        return
    }
    throw Failure("accepted " + label, line: line)
}

private final class ProgressLog: @unchecked Sendable {
    private var events: [FolderProgress] = []
    private let lock = NSLock()

    func record(_ event: FolderProgress) {
        lock.lock()
        defer { lock.unlock() }
        events.append(event)
    }

    func validate(_ plan: FolderReceipt) throws {
        lock.lock()
        defer { lock.unlock() }
        for phase in ["scan", "upload", "verify", "restore"] {
            let latest = events.last { $0.phase == phase }
            try check(latest?.files == plan.files && latest?.bytes == plan.bytes,
                      "complete logical progress for " + phase)
        }
    }
}

@main
struct FolderChecks {
    static let account = String(repeating: "a", count: 32)
    static let bucket = "astra-gateway-test"
    static let prefix = "isolated"
    static let path = "Projects/demo + #/node_modules"
    static let fakeID = String(repeating: "a", count: 64)

    static func locationChecks() throws -> R2Location {
        let endpoint = "https://\(account).r2.cloudflarestorage.com"
        let profile = try R2Location(address: " \(account)\n", bucket: bucket, prefix: prefix)
        try check(profile.endpoint == endpoint && profile.display == "\(bucket)/\(prefix)",
                  "canonical R2 location")
        let embedded = try R2Location(address: "\(endpoint)/\(bucket)/", bucket: "", prefix: prefix)
        try check(embedded == profile && validID(profile.id), "stable profile ID")
        let encoded = try JSONEncoder().encode(profile)
        try check(try JSONDecoder().decode(R2Location.self, from: encoded) == profile, "profile round trip")
        for region in ["eu", "us", "fedramp"] {
            let url = "https://\(account).\(region).r2.cloudflarestorage.com"
            let regional = try R2Location(address: url, bucket: bucket, prefix: prefix)
            try check(regional.endpoint == url && regional.id != profile.id, "distinct region")
        }
        let invalid = [
            ("https://example.org", bucket, prefix),
            ("http://\(account).r2.cloudflarestorage.com", bucket, prefix),
            ("https://user@\(account).r2.cloudflarestorage.com", bucket, prefix),
            ("https://\(account).r2.cloudflarestorage.com.evil.test", bucket, prefix),
            (endpoint + ":443", bucket, prefix), (endpoint + "?key=no", bucket, prefix),
            (endpoint + "#secret", bucket, prefix), (endpoint + "/other", bucket, prefix),
            (endpoint + "/bucket/private", "", prefix), (endpoint, "UPPERCASE", prefix),
            (account, "-bucket", prefix), (account, "ab", prefix), (account, bucket, ""),
            (account, bucket, "../other"), (account, bucket, "dir/../out"),
            (account, bucket, "/prefix"), (account, bucket, "a//b"), (account, bucket, "a/%2e"),
            (account, bucket, String(repeating: "p", count: 513))
        ]
        for (address, name, key) in invalid {
            do {
                _ = try R2Location(address: address, bucket: name, prefix: key)
                throw Failure("accepted malformed R2 location")
            } catch is R2Failure {}
        }
        for bad in ["", "two words", "bad\nheader", String(repeating: "s", count: 513)] {
            do {
                _ = try R2Secret(id: "ephemeral-id", secret: bad)
                throw Failure("accepted malformed secret")
            } catch is R2Failure {}
        }
        return profile
    }

    static func run() async throws {
        let env = ProcessInfo.processInfo.environment
        let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        let source = root.appendingPathComponent("Input + folder/node_modules", isDirectory: true)
        let destination = root.appendingPathComponent("Fresh recovery", isDirectory: true)
        let workspace = root.appendingPathComponent("Astra FS.app/Contents/Resources/Workspace")
        let home = root.appendingPathComponent("Profile")
        guard let interpreter = env["ASTRA_TEST_PYTHON"], env["CFFIXED_USER_HOME"] == root.path
        else { throw Failure("launch from test_folder_desktop.py in a disposable home") }
        let python = URL(fileURLWithPath: interpreter)
        let profile = try locationChecks()
        let cloud = CommandLine.arguments.contains("--loopback")
        let secret = try R2Secret(id: "ephemeral-id", secret: "ephemeral-secret", session: "ephemeral-session")
        let client = FolderClient(python: python, workspace: workspace, home: home,
                                  profile: cloud ? profile : nil, secret: cloud ? secret : nil)
        let missing = FolderClient(python: python, workspace: workspace, home: home,
                                   profile: profile, secret: nil)
        let progress = ProgressLog()
        let request = FolderRequest.plan(source: source, branch: "main")
        try await rejected("missing profile secret") { _ = try await missing.run(request, path: path) }
        for badPath in ["/modules", "a/../b", "a//b", "", "."] {
            try await rejected("invalid workspace path") { _ = try request.fields(badPath) }
        }
        try await rejected("branch as revision") {
            _ = try FolderRequest.verify(source: source, revision: "main").fields(path)
        }
        try await rejected("source URL") {
            _ = try FolderRequest.plan(source: URL(string: "https://example.invalid")!, branch: "main").fields(path)
        }
        for folder in [home, workspace] {
            try await rejected("private folder", containing: "private") {
                _ = try await client.run(.plan(source: folder, branch: "main"), path: path)
            }
        }
        let plan = try await client.run(request, path: path, progress: { progress.record($0) })
        try check(plan.files == 4 && plan.directories == 4 && plan.links == 1 && plan.bytes > 0,
                  "reviewable npm inventory")
        let copy = FolderRequest.copy(source: source, branch: "main", plan: plan)
        try await rejected("different destination") { _ = try copy.fields("Other/node_modules") }
        let receipt = try await client.run(copy, path: path, progress: { progress.record($0) })
        guard let revision = receipt.commit else { throw Failure("missing commit") }
        try check(plan.matches(receipt) && revision != plan.base, "copy identified the reviewed folder")
        try await rejected("stale publication", containing: "branch changed") {
            _ = try await client.run(copy, path: path)
        }
        let verify = FolderRequest.verify(source: source, revision: revision)
        let verified = try await client.run(verify, path: path, progress: { progress.record($0) })
        try check(receipt.matches(verified) && verified.commit == revision, "verified exact commit")
        let lock = source.appendingPathComponent(".package-lock.json")
        let original = try Data(contentsOf: lock)
        try Data("changed".utf8).write(to: lock)
        try await rejected("modified local file", containing: "differ") {
            _ = try await client.run(verify, path: path)
        }
        try original.write(to: lock)
        try await rejected("restore over helper data", containing: "private") {
            _ = try await client.run(.restore(destination: home.appendingPathComponent("unsafe"),
                                              revision: revision), path: path)
        }
        let restore = FolderRequest.restore(destination: destination, revision: revision)
        let recovered = try await client.run(restore, path: path, progress: { progress.record($0) })
        try check(receipt.matches(recovered), "restored folder receipt")
        let link = destination.appendingPathComponent(".bin/astra-example")
        try check(try FileManager.default.destinationOfSymbolicLink(atPath: link.path)
                  == "../@scope/astra-example/cli.js", "exact restored target")
        let originalScript = try Data(contentsOf: source.appendingPathComponent("@scope/astra-example/cli.js"))
        try check(try Data(contentsOf: link) == originalScript
                  && FileManager.default.isExecutableFile(atPath: link.path), "usable restored executable")
        try await rejected("overwriting a restore", containing: "new destination") {
            _ = try await client.run(restore, path: path)
        }
        try progress.validate(plan)

        let broken = FolderClient(python: python, workspace: root.appendingPathComponent("Malformed"),
                                  home: home, profile: nil, secret: nil)
        try await rejected("wrong revision in helper receipt") {
            _ = try await broken.run(.verify(source: source, revision: fakeID), path: path)
        }
        try await rejected("wrong manifest in copy receipt", containing: "receipt differs") {
            _ = try await broken.run(copy, path: path)
        }
        print(revision)
    }

    static func main() async {
        do { try await run() }
        catch {
            FileHandle.standardError.write(Data("Folder checks failed: \(error)\n".utf8))
            exit(1)
        }
    }
}
