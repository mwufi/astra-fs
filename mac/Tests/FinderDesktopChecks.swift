import Foundation

// Run only under test_finder_desktop.py. This main replaces the GUI and uses
// the shipping Companion, FileLink, Snapshot and WorkspaceAPI implementations.
@main
struct FinderDesktopChecks {
    static let asset = "cuts/été 日 + %?#%2F.raw"
    static let movie = "cuts/Scene + #.MoV"
    static let hidden = "cuts/.MOV"
    static let longest = "cuts/" + String(repeating: "x", count: 241) + ".mp4"
    static let suffix = ".astrafile"
    static let small = "cuts/notes.txt"

    static func require(_ condition: Bool, _ message: String) throws {
        if !condition { throw AstraError(message) }
    }

    static func client(_ role: String, _ origin: String) throws -> WorkspaceAPI {
        let token = try Credentials.read(URL(fileURLWithPath: "tokens/" + role + ".token"))
        return WorkspaceAPI(origin: try SessionOrigin(address: origin, token: token))
    }

    static func projection(_ source: SessionOrigin, _ commit: String) throws -> Snapshot {
        let gateway = try Gateway(origin: source.url.absoluteString, token: source.token)
        return try Snapshot(gateway: gateway, ref: commit, safePreviews: true)
    }

    static func document(_ root: URL, _ relative: String) -> URL {
        URL(fileURLWithPath: root.path + "/" + relative, isDirectory: false)
    }

    static func resolve(_ root: URL, _ tree: FileTree, _ projected: Snapshot) throws -> [String: RemoteFile] {
        let links = [asset, movie, hidden, longest]
        let expected = Set(links.map { $0 + suffix } + [small])
        let visible = Set((projected.children["cuts"] ?? []).map(\.path))
        try require(visible == expected, "Safe preview listing did not match the pinned files.")
        try require((longest + suffix).split(separator: "/").last?.utf8.count == 255, "Bad boundary fixture.")
        var resolved = [String: RemoteFile]()
        for original in links {
            let link = original + suffix
            let url = document(root, link)
            guard let entry = projected.entries[link], let size = entry.size, size > 16, size < 1024,
                  let file = FileLink.resolve(url, volume: root, entries: tree.entries),
                  file.path.utf8.elementsEqual(original.utf8) else { throw AstraError("Link resolution failed.") }
            let body = try projected.read(entry, range: 0..<size)
            let partial = try projected.read(entry, range: 3..<16)
            let json = try JSONSerialization.jsonObject(with: body) as? [String: Any]
            try require(partial == body[3..<16] && json?.count == 3 && json?["v"] as? Int == 1
                        && json?["commit"] as? String == tree.commit && json?["path"] as? String == original,
                        "The document contained unexpected fields, source bytes or a stale pin.")
            resolved[original] = file
        }

        // Foundation and the mount table may spell the same root differently.
        let alias = root.path.hasPrefix("/private/var/") ? String(root.path.dropFirst(8)) : root.path
        let short = URL(fileURLWithPath: alias + "/" + movie + suffix, isDirectory: false)
        try require(FileLink.resolve(short, volume: root, entries: tree.entries) == resolved[movie],
                    "Volume path normalization failed.")

        let valid = document(root, movie + suffix)
        let oldRoot = root.deletingLastPathComponent().appendingPathComponent("Drive-" + UUID().uuidString)
        let outside = URL(fileURLWithPath: root.path + "-old/" + movie + suffix, isDirectory: false)
        let path = String(valid.absoluteString.dropFirst("file://".count))
        let invalid = [
            outside, document(oldRoot, movie + suffix), document(root, "../elsewhere/" + movie + suffix),
            document(root, movie),
            document(root, small + suffix), document(root, "cuts" + suffix),
            document(root, "cuts/missing.mp4" + suffix), document(root, movie + suffix + suffix),
            URL(string: valid.absoluteString + "?ref=other")!, URL(string: valid.absoluteString + "#fragment")!,
            URL(string: valid.absoluteString + "/")!,
            URL(string: "file://example.invalid" + path)!, URL(string: "https://example.invalid" + path)!,
            URL(string: "file://user@" + path)!, URL(string: "file://:1234" + path)!,
            URL(string: "file://:password@" + path)!,
            URL(string: valid.absoluteString.replacingOccurrences(of: "/cuts/", with: "/other/../cuts/"))!,
            URL(string: valid.absoluteString.replacingOccurrences(of: "/cuts/", with: "/other/%2e%2e/cuts/"))!,
            URL(string: valid.absoluteString.replacingOccurrences(of: "/cuts/", with: "/cuts/./"))!,
            URL(string: valid.absoluteString.replacingOccurrences(of: "/cuts/", with: "/cuts%2F"))!,
        ]
        for (index, url) in invalid.enumerated() {
            try require(FileLink.resolve(url, volume: root, entries: tree.entries) == nil,
                        "Accepted malformed document variant \(index).")
        }
        return resolved
    }

    static func run() async throws {
        guard CommandLine.arguments.count == 2,
              CommandLine.arguments[1].range(of: #"^http://127\.0\.0\.1:[0-9]+\z"#,
                                             options: .regularExpression) != nil else {
            throw AstraError("Use test_finder_desktop.py to create a loopback workspace.")
        }
        let agent = try client("agent", CommandLine.arguments[1])
        let viewer = try client("viewer", CommandLine.arguments[1])
        func publish(_ name: String, as path: String, base: String, branch: String = "main") async throws -> String {
            try await agent.upload(URL(fileURLWithPath: name), remote: path, branch: branch,
                                   base: base, limit: 16 << 20) { _, _, _ in }
        }
        var base = try await agent.tree("main").commit
        for (source, path) in [("payload", asset), ("movie.mov", movie), ("tiny", small),
                               ("tiny", hidden), ("tiny", longest)] {
            base = try await publish(source, as: path, base: base)
        }
        let tree = try await viewer.tree(base)
        let projected = try projection(viewer.origin, tree.commit)
        // Advance main before mounting the older ID. Switching the helper to main
        // would now point at an unmountable tree. A long name must never truncate.
        let overlong = "cuts/y" + longest.dropFirst("cuts/".count)
        let bad = try await publish("tiny", as: overlong, base: base)
        do {
            _ = try projection(viewer.origin, bad)
            throw AstraError("A 256-byte projected name was accepted.")
        } catch FinderError.previewName {}
        try await agent.fork(commit: base, name: "collision")
        let clash = try await publish("tiny", as: movie + ".ASTRAFILE", base: base, branch: "collision")
        do {
            _ = try projection(viewer.origin, clash)
            throw AstraError("Case-insensitive collision with a generated document was accepted.")
        } catch FinderError.previewName {}
        let refused = Companion(local: false)
        do {
            _ = try await refused.mount(viewer.origin, commit: clash)
            refused.stop()
            throw AstraError("Unsafe snapshot mounted instead of failing closed.")
        } catch let error as AstraError where error.localizedDescription.contains("could not mount") {}
        let before = try await Companion(local: false).prepareSidebar()
        let shortcut = before.appendingPathComponent("Connect to Astra FS.astradrive", isDirectory: false)
        try require(Companion.isDriveShortcut(shortcut), "The prepared shortcut was rejected.")
        let copy = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
            .appendingPathComponent(shortcut.lastPathComponent, isDirectory: false)
        try FileManager.default.copyItem(at: shortcut, to: copy)
        defer { try? FileManager.default.removeItem(at: copy) }
        try require(!Companion.isDriveShortcut(copy)
                    && !Companion.isDriveShortcut(URL(string: shortcut.absoluteString + "?ref=other")!),
                    "A copied or forged drive shortcut was accepted.")
        let bridge = Companion(local: false)
        defer {
            bridge.stop()
            if bridge.process.isRunning { bridge.process.waitUntilExit() }
        }
        let root = try await bridge.mount(viewer.origin, commit: tree.commit)
        let during = try await Companion(local: false).prepareSidebar()
        try require(before.path == during.path && during.path == root.deletingLastPathComponent().path
                    && Companion.isDriveShortcut(shortcut),
                    "The Favorites folder changed while mounting.")
        try require(bridge.process.arguments == [viewer.origin.url.absoluteString, base, "--safe-previews"]
                    && bridge.process.isRunning, "Helper did not mount the pin in safe mode.")
        let values = try root.resourceValues(forKeys: [.volumeLocalizedNameKey, .volumeIsBrowsableKey, .isVolumeKey])
        try require(values.isVolume == true && values.volumeIsBrowsable == true
                    && values.volumeLocalizedName == "Astra FS", "Expected a browsable Astra FS volume.")
        let files = try resolve(root, tree, projected)

        // Wait for the controller to check real mount flags and zero file bytes.
        let report: [String: Any] = ["volume": root.path, "links": files.count, "commit": tree.commit]
        try FileHandle.standardOutput.write(contentsOf: JSONSerialization.data(withJSONObject: report) + Data([10]))
        guard let action = readLine(), ["read", "read-eject"].contains(action) else {
            throw AstraError("The mount controller disconnected.")
        }
        for (path, local, n) in [(asset, "payload", 4096), (movie, "movie.mov", 1024)] {
            guard let item = files[path], let size = item.size, size > n else { throw AstraError("Missing fixture.") }
            let bytes = try await viewer.read(item, commit: tree.commit, range: (size - Int64(n))..<size)
            try require(try Data(contentsOf: URL(fileURLWithPath: local)).suffix(n) == bytes,
                        "The document opened the wrong remote bytes.")
        }
        if action == "read-eject" {
            // The Python controller already checked the exact temporary parent,
            // drive name, source, and mount flags before sending this command.
            try await FileManager.default.unmountVolume(at: root, options: .withoutUI)
        } else {
            bridge.stop()
        }
        let deadline = ProcessInfo.processInfo.systemUptime + 20
        while bridge.process.isRunning && ProcessInfo.processInfo.systemUptime < deadline {
            try await Task.sleep(for: .milliseconds(25))
        }
        try require(!bridge.process.isRunning && bridge.process.terminationStatus == 0,
                    "The bundled helper failed to eject.")
        let after = try await Companion(local: false).prepareSidebar()
        try require(after.path == before.path && Companion.isDriveShortcut(shortcut),
                    "The Favorites shortcut changed after ejection.")
    }

    static func main() async {
        do { try await run() }
        catch {
            FileHandle.standardError.write(Data(("Finder checks failed. " + error.localizedDescription + "\n").utf8))
            exit(1)
        }
    }
}
