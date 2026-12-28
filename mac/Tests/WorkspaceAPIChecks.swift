import Foundation

// The Python launcher owns a temporary current directory, gateway and grant files.
private struct CheckFailed: Error, CustomStringConvertible {
    let description: String
    init(_ name: String, line: Int = #line) { description = "Line \(line) failed \(name)" }
}

private func check(_ passed: Bool, _ name: String, line: Int = #line) throws {
    if !passed { throw CheckFailed(name, line: line) }
}

private func rejected(_ name: String, containing text: String = "", line: Int = #line,
                      _ run: () async throws -> Void) async throws {
    do {
        try await run()
    } catch let error as AstraError {
        try check(text.isEmpty || error.localizedDescription.contains(text), "wrong error for " + name, line: line)
        return
    }
    throw CheckFailed("accepted " + name, line: line)
}

private func cancelled<T>(_ task: Task<T, Error>, line: Int = #line) async throws {
    do { _ = try await task.value }
    catch is CancellationError { return }
    catch let error as URLError where error.code == .cancelled { return }
    throw CheckFailed("cancelled task completed", line: line)
}

private func local(_ path: String) -> URL { URL(fileURLWithPath: path) }

@main
struct WorkspaceAPIChecks {
    static let pin = String(repeating: "a", count: 64)
    static let path = "clips/小 + # ? 100%/Café & take+.MOV"
    static let block: Int64 = 8 << 20

    static func setupChecks() async throws {
        let installed = ProcessInfo.processInfo.environment["ASTRA_TEST_PYTHON"]!
        let python = await Companion.supportedPython(candidates: ["/missing/python", "/usr/bin/false", installed])
        try check(python?.path == installed, "use the first Python with SQLite and a supported version")
        let missing = await Companion.supportedPython(candidates: ["/usr/bin/false"])
        try check(missing == nil, "do not launch an incompatible local helper")
        let suite = "dev.astrafs.test.\(UUID().uuidString)"
        let isolated = UserDefaults(suiteName: suite)!
        defer { isolated.removePersistentDomain(forName: suite) }
        let saved = SavedGateways(defaults: isolated)
        let first = "https://first.example.invalid"
        let next = "https://second.example.invalid:8443"
        isolated.set(first, forKey: "origin")
        try check(saved.contains(first + "/"), "existing saved origin")
        saved.update(next, keep: true)
        saved.update("http://127.0.0.1:9443", keep: true)
        saved.update("https://second.example.invalid:8443/?x=1", keep: true)
        try check(saved.all == [next, first], "retain only distinct authenticated origins")
        saved.update(first, keep: true)
        try check(saved.all == [first, next] && !saved.contains(first + ":8080"), "reorder without merging ports")
        saved.update(first + "/", keep: false)
        try check(saved.all == [next] && !saved.contains(first), "forget one workspace at a time")
    }

    static func validation() async throws {
        try await setupChecks()
        let remote = URL(string: "https://render.example.invalid")!
        let setup = agentCommands(url: remote, commit: pin, branch: nil, local: nil)
        try check(setup == "unset ASTRA_TOKEN_FILE ASTRA_BRANCH &&\nexport ASTRA_URL='https://render.example.invalid' &&\nexport ASTRA_PIN='\(pin)'",
                  "remote pinned setup must clear previous grants and avoid a request")
        let current = agentCommands(url: remote, commit: pin, branch: "daily", local: nil)
        try check(current == setup + " &&\nexport ASTRA_BRANCH='daily'", "remote branch setup")
        let worker = LocalAgent(home: local("/home/Pat's Files"), python: local("/usr/bin/python3"),
                                client: local("/app/scripts/astra.py"))
        let loopback = URL(string: "http://127.0.0.1:8080")!
        let history = agentCommands(url: loopback, commit: pin, branch: nil, local: worker)
        try check(history.contains("export ASTRA_TOKEN_FILE='/home/Pat'\\''s Files/access/viewer.token'") &&
                  !history.contains("agent.token") && !history.contains("export ASTRA_BRANCH"),
                  "pinned local setup selects the viewer and quotes paths")
        let live = agentCommands(url: loopback, commit: pin, branch: "main", local: worker)
        try check(live.contains("export ASTRA_BRANCH='main'") && live.contains("access/agent.token'") &&
                  live.hasSuffix("ls --ref \"$ASTRA_PIN\""), "local setup binds the branch and commit")
        try check(validID(pin) && !validID(pin.uppercased()) && !validID(pin + "1"), "ID syntax")
        try check(validBranch("edit-4.1_rc") && !validBranch(pin) && !validBranch("main\n"), "branch syntax")
        for value in ["", ".", "..", "a/../b", "dir//file", "/abs", "a/", "a\0", String(repeating: "é", count: 128)] {
            try check(!validPath(value), "rejected path")
        }
        try check(validPath(path), "UTF-8 filename")
        let target = SnapshotLink(commit: pin, path: path, at: 72.96)
        try check(SnapshotLink(target.text) == target, "round-trip a video location")
        let route = "astrafs://view/\(pin)?path="
        try check(SnapshotLink(route + "renders%2Fscene%20%2B%201%20%232.mp4&at=72.96")
                  == SnapshotLink(commit: pin, path: "renders/scene + 1 #2.mp4", at: 72.96), "agent URL")
        for bad in ["../film.mp4", "a.mp4&at=-2", "a.mp4&at=inf", "a.mp4&at=3600000", "a.mp4&at=1&at=2",
                    "x.mov&host=elsewhere", "a&path=b", "x.pdf&at=3", "a#frag", "a&token=oops", "%FF"] {
            try check(SnapshotLink(route + bad) == nil, "unsupported link parameter")
        }
        for host in ["user@view", "view:8080", "view.example.com", "other", "view@localhost"] {
            try check(SnapshotLink("astrafs://\(host)/\(pin)?path=a.mp4") == nil, "invalid link authority")
        }
        for address in ["http://example.org", "https://token@example.org", "https://example.org:0",
                        "https://example.org/path", "https://example.org?token", "http://localhost#frag",
                        "http://127.0.0.1.example.org", "file:///foo", "https://x%2Fy", "https://x\\y"] {
            try await rejected("unsafe gateway") { _ = try SessionOrigin.validated(address) }
        }
        for address in ["https://example.org", "http://[::1]:8787", "http://localhost", "http://127.0.0.1:1"] {
            try check(try SessionOrigin.validated(address + "/").absoluteString == address, "origin normalization")
        }
        try await rejected("bad token") {
            _ = try SessionOrigin(address: "https://example.org", token: "astra_v1_" + pin + "\r\ninjected")
        }
        let item = RemoteFile(path: "file", kind: "file", mtime: 1, mode: 420, size: 3)
        let orphan = RemoteFile(path: "missing/file", kind: "file", mtime: 1, mode: 420, size: 3)
        for broken in [[item, item], [orphan]] {
            try await rejected("malformed tree") { _ = try FileTree(commit: pin, entries: broken).validated(ref: pin) }
        }
        let movie = RemoteFile(path: "film.mp4", kind: "file", mtime: 1, mode: 420, size: 1 << 31, content_id: pin)
        let folder = RemoteFile(path: ".astra-previews", kind: "dir", mtime: 1, mode: 493, size: nil)
        let preview = RemoteFile(path: folder.path + "/" + pin + ".mp4", kind: "file", mtime: 2, mode: 420, size: 1024)
        let tree = try FileTree(commit: pin, entries: [movie, folder, preview]).validated(ref: pin)
        try check(tree.preview(for: movie) == preview && preview.isVideoCompanion, "preview by chunk identity")
        try check(tree.preview(for: preview) == nil, "no recursive preview")
        var replacement = movie
        replacement.content_id = String(repeating: "b", count: 64)
        let next = FileTree(commit: pin, entries: [replacement, folder, preview])
        try check(next.preview(for: replacement) == nil && next.preview(for: movie) == nil, "stale preview")
        replacement.content_id = nil
        try check(FileTree(commit: pin, entries: [replacement, folder, preview]).preview(for: replacement) == nil,
                  "legacy tree uses original")
        replacement.content_id = "../untrusted"
        let malformed = FileTree(commit: pin, entries: [replacement])
        try await rejected("malformed content ID") { _ = try malformed.validated(ref: pin) }
    }

    static func live(_ address: String) async throws {
        func client(_ grant: String) throws -> WorkspaceAPI {
            let token = try String(contentsOf: local("tokens/" + grant + ".token"), encoding: .utf8)
            return WorkspaceAPI(origin: try SessionOrigin(address: address, token: token))
        }
        let renderer = try client("renderer")
        let viewer = try client("viewer")
        let viewerGrant = try await viewer.access()
        let grant = try await renderer.access()
        let limit = grant.max_upload
        try check(viewerGrant.branch == nil && !viewerGrant.fork && !viewerGrant.writable("main"), "viewer grant")
        try check(grant.writable("render") && !grant.writable("main") && grant.subtree == "clips"
                  && grant.fork && limit == block * 2, "scoped grant")
        let main = try await viewer.tree("main")
        try check(main.entries.isEmpty && validID(main.commit), "empty workspace")
        let base = main.commit
        let source = local("source.bin")
        let empty = local("empty")
        let data = try Data(contentsOf: source)
        let size = Int64(data.count)
        try await rejected("invalid token", containing: "token") {
            let invalid = try SessionOrigin(address: address, token: "astra_v1_" + pin)
            _ = try await WorkspaceAPI(origin: invalid).access()
        }
        try await rejected("viewer fork", containing: "cannot write") {
            try await viewer.fork(commit: base, name: "render")
        }
        try await rejected("out-of-scope fork", containing: "cannot write") {
            try await renderer.fork(commit: base, name: "other")
        }
        try await renderer.fork(commit: base, name: "render")
        try check(try await viewer.branches() == ["main", "render"], "branch list")
        try await rejected("duplicate fork", containing: "branch changed") {
            try await renderer.fork(commit: base, name: "render")
        }

        func put(_ api: WorkspaceAPI, _ input: URL, _ remote: String, _ parent: String,
                 on branch: String = "render") async throws -> String {
            try await api.upload(input, remote: remote, branch: branch, base: parent, limit: limit) { _, _, _ in }
        }
        for (client, branch, remote) in [(viewer, "render", path), (renderer, "main", path),
                                         (renderer, "render", "clips-extra/take.mov")] {
            try await rejected("out-of-scope write", containing: "cannot write") {
                _ = try await put(client, empty, remote, base, on: branch)
            }
        }
        try FileManager.default.createSymbolicLink(at: local("alias"), withDestinationURL: source)
        try await rejected("symlink source", containing: "open") {
            _ = try await put(renderer, local("alias"), path, base)
        }
        try await rejected("source over the upload budget", containing: "limit") {
            _ = try await renderer.upload(source, remote: path, branch: "render",
                                          base: base, limit: size - 1) { _, _, _ in }
        }
        let interrupted = Task {
            try await renderer.upload(source, remote: path, branch: "render", base: base, limit: limit) {
                sent, _, hashing in
                if !hashing && sent == block { withUnsafeCurrentTask { $0?.cancel() } }
            }
        }
        try await cancelled(interrupted)
        try check(try await viewer.tree("render").commit == base, "cancelled upload changed head")
        let first = try await put(renderer, source, path, base)
        try check(validID(first) && first != base, "resumed upload receipt")
        try check(try await put(renderer, source, path, base) == first, "receipt replay")
        try await rejected("stale base", containing: "branch changed") {
            _ = try await put(renderer, empty, "clips/stale", base)
        }
        let tree = try await viewer.tree(first)
        guard let file = tree.entries.first(where: { $0.path == path }) else { throw CheckFailed("missing file") }
        try check(tree.commit == first && file.isVideo && file.size == size && file.parent == "clips/小 + # ? 100%",
                  "pinned file metadata")
        let url = viewer.origin.file(path, commit: first)
        try check(url.fragment == nil && url.absoluteString.contains("%2B") && url.absoluteString.contains("%23"),
                  "encoded plus and hash")
        let tail = (size - 23)..<size
        for range in [0..<1, 131070..<131077, (block - 3)..<(block + 4), tail, size..<size] {
            let bytes = try await viewer.read(file, commit: first, range: range)
            try check(bytes == data[Int(range.lowerBound)..<Int(range.upperBound)], "exact range")
        }
        for range in [(-1)..<2, 0..<(block + 1), size..<(size + 1)] {
            try await rejected("invalid range") { _ = try await viewer.read(file, commit: first, range: range) }
        }
        try await rejected("mutable read") { _ = try await viewer.read(file, commit: "render", range: 0..<1) }

        let interruptedExport = Task {
            try await viewer.save(file, commit: first, destination: local("cancelled")) { received in
                if received == block { withUnsafeCurrentTask { $0?.cancel() } }
            }
        }
        try await cancelled(interruptedExport)
        // A different writer claims the destination between the two range GETs.
        let raced = local("raced")
        try await rejected("concurrent export") {
            try await viewer.save(file, commit: first, destination: raced) { received in
                if received == block { try? Data("keep".utf8).write(to: raced, options: .withoutOverwriting) }
            }
        }
        try check(try Data(contentsOf: raced) == Data("keep".utf8), "clobbered concurrent writer")
        let dangling = local("dangling")
        try FileManager.default.createSymbolicLink(at: dangling, withDestinationURL: local("absent"))
        for occupied in [raced, dangling] {
            try await rejected("occupied destination", containing: "new name") {
                try await viewer.save(file, commit: first, destination: occupied) { _ in }
            }
        }
        try await viewer.save(file, commit: first, destination: local("exported")) { _ in }
        let second = try await put(renderer, local("replacement"), path, first)
        let third = try await put(renderer, empty, "clips/empty", second)
        let latest = try await viewer.tree("render")
        guard let revision = latest.entries.first(where: { $0.path == path }),
              let zero = latest.entries.first(where: { $0.path == "clips/empty" }) else {
            throw CheckFailed("missing replacement or empty file")
        }
        try check(latest.commit == third && zero.size == 0, "new head and empty file")
        try await rejected("overwrite") {
            try await viewer.save(zero, commit: third, destination: local("exported")) { _ in }
        }
        try await viewer.save(zero, commit: third, destination: local("zero")) { _ in }
        try check(try Data(contentsOf: local("zero")).isEmpty, "empty export")
        try check(try await viewer.read(revision, commit: third, range: 0..<7) == Data("updated".utf8), "new bytes")
        try check(try await viewer.read(file, commit: first, range: tail) == data.suffix(23), "old pinned bytes")
        let history = try await viewer.history(third)
        try check(history.map(\.id) == [third, second, first, base] && history[2].title == "Upload source.bin",
                  "first-parent history")
        try await restoredSource(renderer, viewer: viewer, base: third, limit: limit)
        try check(try await viewer.tree("main").commit == base, "isolated branch")
    }

    static func restoredSource(_ renderer: WorkspaceAPI, viewer: WorkspaceAPI,
                               base: String, limit: Int64) async throws {
        // Change the open inode between the first pass and the first upload.
        // Each PUT still carries a valid digest of its own, now incorrect, bytes.
        let changing = local("changing")
        try Data("before".utf8).write(to: changing)
        let writer = try FileHandle(forWritingTo: changing)
        defer { try? writer.close() }
        try await rejected("modified source", containing: "integrity") {
            _ = try await renderer.upload(changing, remote: "clips/changed", branch: "render",
                                          base: base, limit: limit) { sent, _, hashing in
                if !hashing && sent == 0 { try? writer.write(contentsOf: Data("after!".utf8)) }
            }
        }
        try check(try await viewer.tree("render").commit == base, "failed upload changed head")
        // Retry the exact same request. An acknowledged offset of six here
        // would strand the bad payload and return 422 on every retry.
        try Data("before".utf8).write(to: changing)
        let retry = try await renderer.upload(changing, remote: "clips/changed", branch: "render",
                                              base: base, limit: limit) { _, _, _ in }
        let tree = try await viewer.tree("render")
        guard retry == tree.commit, let file = tree.entries.first(where: { $0.path == "clips/changed" }) else {
            throw CheckFailed("restored source was not published")
        }
        try check(try await viewer.read(file, commit: retry, range: 0..<6) == Data("before".utf8),
                  "restored source content")
    }

    static func faults(_ address: String) async throws {
        let api = WorkspaceAPI(origin: try SessionOrigin(address: address, token: "astra_v1_" + pin))
        try await rejected("wrong tree commit") { _ = try await api.tree(pin) }
        try await rejected("invalid branch list") { _ = try await api.branches() }
        try await rejected("wrong history head") { _ = try await api.history(pin) }
        try await rejected("invalid history ID") { _ = try await api.history(String(repeating: "b", count: 64)) }
        try await rejected("invalid receipt offset") {
            _ = try await api.upload(local("empty"), remote: "receipt", branch: "render",
                                     base: pin, limit: block) { _, _, _ in }
        }
        func entry(_ name: String) -> RemoteFile {
            RemoteFile(path: name, kind: "file", mtime: 0, mode: 420, size: 8)
        }
        for name in ["ignored", "span", "hash", "no-hash", "encoded", "oversize", "redirect", "wrong-pin"] {
            try await rejected("invalid " + name) { _ = try await api.read(entry(name), commit: pin, range: 2..<5) }
        }
        let blocked = Task { try await api.read(entry("stall"), commit: pin, range: 2..<5) }
        defer { blocked.cancel() }
        for _ in 0..<500 {
            if FileManager.default.fileExists(atPath: "waiting") { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try check(FileManager.default.fileExists(atPath: "waiting"), "stalled response never started")
        blocked.cancel()
        try await cancelled(blocked)
    }

    static func main() async {
        do {
            let addresses = CommandLine.arguments.dropFirst()
            guard addresses.count == 2, addresses.allSatisfy({
                $0.range(of: #"^http://127\.0\.0\.1:[0-9]+\z"#, options: .regularExpression) != nil
            }) else { throw CheckFailed("use test_workspace_api.py to start both loopback servers") }
            try await validation()
            try await faults(CommandLine.arguments[2])
            try await live(CommandLine.arguments[1])
        } catch {
            FileHandle.standardError.write(Data("Workspace client check failed. \(error)\n".utf8))
            exit(1)
        }
    }
}
