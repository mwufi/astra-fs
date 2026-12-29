import CryptoKit
import Foundation

struct AstraError: LocalizedError {
    let errorDescription: String?
    let status: Int?
    init(_ description: String, status: Int? = nil) {
        errorDescription = description
        self.status = status
    }
}

func validID(_ value: String, count: Int = 64) -> Bool {
    value.utf8.count == count && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
}

func validBranch(_ value: String) -> Bool {
    value.range(of: #"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\z"#, options: .regularExpression) != nil && !validID(value)
}

func validPath(_ path: String) -> Bool {
    !path.isEmpty && path.utf8.count <= 4095 && !path.contains("\0")
        && path.split(separator: "/", omittingEmptySubsequences: false)
            .allSatisfy { (1...255).contains($0.utf8.count) && $0 != "." && $0 != ".." }
}

func digestString(_ digest: SHA256.Digest) -> String {
    digest.map { String(format: "%02x", $0) }.joined()
}

// A location can only be resolved against the user's current workspace. It
// carries neither an endpoint nor a credential, even for private tunnels.
struct SnapshotLink: Equatable, Sendable {
    let commit: String
    let path: String
    let at: Double?

    init(commit: String, path: String, at: Double? = nil) {
        self.commit = commit
        self.path = path
        self.at = at
    }

    init?(_ input: String) {
        let raw = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard raw.utf8.count <= 16_384, raw.utf8.allSatisfy({ (33...126).contains($0) }),
              let parts = URLComponents(string: raw, encodingInvalidCharacters: false),
              parts.scheme == "astrafs", parts.percentEncodedHost == "view",
              parts.port == nil, parts.user == nil, parts.password == nil, parts.fragment == nil,
              parts.percentEncodedPath.hasPrefix("/"),
              let params = parts.queryItems, (1...2).contains(params.count),
              let path = params.first(where: { $0.name == "path" })?.value, validPath(path)
        else { return nil }
        let pin = String(parts.percentEncodedPath.dropFirst())
        guard validID(pin) else { return nil }
        var seconds: Double?
        if params.count == 2 {
            guard let text = params.first(where: { $0.name == "at" })?.value,
                  text.range(of: #"^[0-9]{1,7}(\.[0-9]{1,6})?\z"#, options: .regularExpression) != nil,
                  let time = Double(text), time < 3_600_000,
                  [".mp4", ".mov", ".m4v"].contains(path.suffix(4).lowercased()) else { return nil }
            seconds = time
        }
        self.init(commit: pin, path: path, at: seconds)
    }

    var text: String {
        var parts = URLComponents()
        parts.scheme = "astrafs"
        parts.host = "view"
        parts.path = "/" + commit
        var query = [URLQueryItem(name: "path", value: path)]
        if let at {
            let stamp = String(format: "%.6f", locale: Locale(identifier: "en_US_POSIX"), at)
            query.append(URLQueryItem(name: "at", value: stamp))
        }
        parts.queryItems = query
        parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        return parts.string ?? ""
    }
}

struct RemoteFile: Decodable, Identifiable, Hashable, Sendable {
    let path: String
    let kind: String
    let mtime: Int64
    let mode: Int
    let size: Int64?
    var content_id: String? = nil
    var id: String { path }
    var name: String { path.split(separator: "/").last.map(String.init) ?? path }
    var parent: String { path.lastIndex(of: "/").map { String(path[..<$0]) } ?? "" }
    var ext: String { (name as NSString).pathExtension.lowercased() }
    var isFolder: Bool { kind == "dir" }
    var isFile: Bool { kind == "file" }
    var isVideo: Bool { isFile && [".mov", ".mp4", ".m4v"].contains(name.suffix(4).lowercased()) }
    var isVideoCompanion: Bool {
        isVideo && parent.split(separator: "/").last == ".astra-previews"
            && name.hasSuffix(".mp4") && validID(String(name.dropLast(4)))
    }
    var isImage: Bool { isFile && ["png", "jpg", "jpeg", "heic", "webp", "gif", "tiff"].contains(ext) }
    var isText: Bool {
        isFile && ["md", "markdown", "txt", "json", "csv", "toml", "ini", "py", "swift", "rs", "blood",
                   "srt", "vtt", "js", "ts", "css", "html", "xml", "log", "sh", "yaml", "yml"].contains(ext)
    }
    var modified: Date { Date(timeIntervalSince1970: Double(mtime) / 1e9) }
}

struct FileTree: Decodable, Sendable {
    let commit: String
    let entries: [RemoteFile]

    // Match a companion in the same immutable snapshot by source bytes. A
    // replacement at the original path must never inherit the old preview.
    func preview(for file: RemoteFile) -> RemoteFile? {
        guard file.isVideo, !file.isVideoCompanion, let digest = file.content_id,
              validID(digest), entries.contains(file) else { return nil }
        let prefix = file.parent.isEmpty ? "" : file.parent + "/"
        let path = prefix + ".astra-previews/" + digest + ".mp4"
        return entries.first {
            $0.path.utf8.elementsEqual(path.utf8) && $0.isFile && ($0.size ?? 0) > 0
        }
    }

    func validated(ref: String) throws -> Self {
        guard validID(commit), !validID(ref) || ref == commit else { throw AstraError("Unexpected workspace revision.") }
        var dirs: Set<String> = [""]
        var paths: Set<String> = []
        for entry in entries {
            guard validPath(entry.path), paths.insert(entry.path).inserted,
                  ["file", "dir", "link"].contains(entry.kind),
                  entry.content_id.map({ entry.isFile && validID($0) }) ?? true,
                  !entry.isFile || (entry.size ?? -1) >= 0 else {
                throw AstraError("The snapshot contains an invalid or duplicate path.")
            }
            if entry.isFolder { dirs.insert(entry.path) }
        }
        guard entries.allSatisfy({ dirs.contains($0.parent) }) else {
            throw AstraError("This snapshot is missing a parent folder.")
        }
        return self
    }
}

struct R2Traffic: Decodable, Sendable {
    let received_bytes: Int64
    let pack_bytes: Int64
    let metadata_bytes: Int64
    let get_requests: Int64
    let range_requests: Int64
    let cache_hits: Int64
}

struct Access: Codable, Sendable {
    let branch: String?
    let subtree: String?
    let fork: Bool
    let max_upload: Int64

    func writable(_ name: String) -> Bool { branch == "*" || branch == name }
}

struct Revision: Decodable, Identifiable, Sendable {
    let id: String
    let message: String
    let time_ns: Int64
    var title: String { message.components(separatedBy: "\n").first ?? "" }
    var date: Date { Date(timeIntervalSince1970: Double(time_ns) / 1e9) }
}

struct SessionOrigin: Sendable {
    let url: URL
    let token: String

    static func validated(_ raw: String) throws -> URL {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.utf8.allSatisfy({ (33...126).contains($0) }), !text.contains("%"), !text.contains("\\"),
              var parts = URLComponents(string: text),
              let host = parts.percentEncodedHost?.lowercased(), !host.isEmpty,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              parts.path.isEmpty || parts.path == "/", (1...65535).contains(parts.port ?? 443),
              parts.scheme?.lowercased() == "https" ||
                (parts.scheme?.lowercased() == "http" && ["localhost", "127.0.0.1", "[::1]"].contains(host))
        else { throw AstraError("Enter an HTTPS server address, or use HTTP on localhost for a private tunnel.") }
        parts.path = ""
        parts.host = host
        guard let url = parts.url else { throw AstraError("Invalid server address.") }
        return url
    }

    init(address: String, token: String) throws {
        url = try Self.validated(address)
        let cleaned = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard cleaned.hasPrefix("astra_v1_"), validID(String(cleaned.dropFirst(9))) else {
            throw AstraError("Use an Astra workspace token. It begins with astra_v1_.")
        }
        self.token = cleaned
    }

    func endpoint(_ route: String, _ query: [String: String] = [:]) -> URL {
        var parts = URLComponents(url: url, resolvingAgainstBaseURL: false)!
        parts.path = "/v1/" + route
        if !query.isEmpty {
            parts.queryItems = query.sorted(by: { $0.key < $1.key }).map { URLQueryItem(name: $0.key, value: $0.value) }
            parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        }
        return parts.url!
    }
    func file(_ path: String, commit: String) -> URL {
        endpoint("file", ["path": path, "ref": commit])
    }
}

// Each operation has a single serialized callback stream. Inspect headers before
// accepting data, even when a proxy ignores Range and offers the whole movie.
private final class Response: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private let limit: Int
    private let expected: Int
    private let span: String?
    private let commit: String?
    private var buffer = Data()
    private var failure: Error?
    private var continuation: CheckedContinuation<Data, Error>?
    private var received: HTTPURLResponse?

    init(limit: Int, expected: Int, span: String?, commit: String? = nil) {
        self.limit = limit
        self.expected = expected
        self.span = span
        self.commit = commit
    }

    func receive(_ request: URLRequest) async throws -> Data {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.urlCredentialStorage = nil
        config.httpCookieStorage = nil
        config.timeoutIntervalForResource = request.timeoutInterval + 10
        let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let task = session.dataTask(with: request)
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { result in
                continuation = result
                if Task.isCancelled {
                    continuation = nil
                    result.resume(throwing: CancellationError())
                } else {
                    task.resume()
                }
            }
        } onCancel: {
            task.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping @Sendable (URLSession.ResponseDisposition) -> Void) {
        guard let http = response as? HTTPURLResponse, http.statusCode == expected else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            switch code {
            case 401: failure = AstraError("The token is invalid, expired or revoked. Reconnect with a new token.")
            case 403: failure = AstraError("This token cannot write to the selected branch or folder.")
            case 404: failure = AstraError("This branch, file or upload is no longer available.")
            case 409: failure = AstraError("The branch changed. Refresh and review the latest version before publishing.")
            case 413: failure = AstraError("The gateway declined a transfer that exceeds its size limit.")
            case 422: failure = AstraError("The received data failed its integrity check.")
            case 507: failure = AstraError("The gateway has insufficient space to stage this file.")
            default: failure = AstraError("The server returned an unexpected response (HTTP \(code)).")
            }
            if let message = failure?.localizedDescription {
                failure = AstraError(message, status: code)
            }
            return completionHandler(.cancel)
        }
        guard http.expectedContentLength <= Int64(limit),
              (http.value(forHTTPHeaderField: "Content-Encoding") ?? "identity").lowercased() == "identity",
              span == nil || (http.value(forHTTPHeaderField: "X-Astra-Commit") == commit
                             && http.value(forHTTPHeaderField: "Content-Range") == span
                             && http.expectedContentLength == Int64(limit)) else {
            failure = AstraError("The response does not match the requested bytes.")
            return completionHandler(.cancel)
        }
        received = http
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard buffer.count <= limit - data.count else {
            failure = AstraError("The gateway sent too many bytes.")
            return dataTask.cancel()
        }
        buffer.append(data)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let continuation else { return }
        self.continuation = nil
        if let failure = failure ?? error {
            continuation.resume(throwing: failure)
        } else if received == nil {
            continuation.resume(throwing: AstraError("No gateway response."))
        } else if span != nil && (buffer.count != limit ||
                    received?.value(forHTTPHeaderField: "X-Astra-SHA256") != digestString(SHA256.hash(data: buffer))) {
            continuation.resume(throwing: AstraError("The downloaded range failed verification."))
        } else {
            continuation.resume(returning: buffer)
        }
    }
}

struct WorkspaceAPI: Sendable {
    let origin: SessionOrigin
    private static let block = 8 << 20
    private struct Branches: Decodable { let branches: [String] }
    private struct Log: Decodable { let commits: [Revision] }
    private struct Head: Decodable { let commit: String }
    private struct Stage: Decodable {
        let id: String
        let offset: Int64
        let chunk_size: Int
        let commit: String?
        let move_from: String?
        let path: String?

        func matches(_ target: String, from source: String?) -> Bool {
            guard let source else { return move_from == nil && path?.utf8.elementsEqual(target.utf8) != false }
            return move_from?.utf8.elementsEqual(source.utf8) == true &&
                path?.utf8.elementsEqual(target.utf8) == true
        }
    }

    private func request(_ url: URL, method: String = "GET", timeout: TimeInterval = 35) -> URLRequest {
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        req.httpMethod = method
        req.setValue("Bearer " + origin.token, forHTTPHeaderField: "Authorization")
        req.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        return req
    }

    private func json<T: Decodable>(_ route: String, _ query: [String:String] = [:],
                                    post: [String:Any]? = nil, timeout: TimeInterval = 45) async throws -> T {
        var req = request(origin.endpoint(route, query), method: post == nil ? "GET" : "POST", timeout: timeout)
        if let post {
            req.httpBody = try JSONSerialization.data(withJSONObject: post)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let bytes = try await Response(limit: 32 << 20, expected: 200, span: nil).receive(req)
        return try JSONDecoder().decode(T.self, from: bytes)
    }

    func tree(_ ref: String) async throws -> FileTree {
        guard validBranch(ref) || validID(ref) else { throw AstraError("Enter a branch name or commit ID.") }
        let tree: FileTree = try await json("tree", ["ref": ref])
        return try tree.validated(ref: ref)
    }

    func branches() async throws -> [String] {
        let result: Branches = try await json("branches")
        guard result.branches.allSatisfy(validBranch) else { throw AstraError("Invalid branch list.") }
        return result.branches
    }

    func access() async throws -> Access { try await json("access") }

    func r2Traffic() async throws -> R2Traffic? {
        struct Record: Decodable { let r2: R2Traffic? }
        let record: Record = try await json("meter")
        return record.r2
    }

    func head(_ ref: String) async throws -> String {
        guard validBranch(ref) || validID(ref) else { throw AstraError("Invalid reference.") }
        let reply: Head = try await json("head", ["ref": ref])
        guard validID(reply.commit), !validID(ref) || reply.commit == ref else {
            throw AstraError("Unexpected head revision.")
        }
        return reply.commit
    }

    // Every metadata operation carries the exact base reviewed by the caller.
    enum Change: Sendable {
        case makeDirectory(String)
        case rename(String, String)
        case remove(String)
    }

    func apply(_ change: Change, branch: String, base: String) async throws -> String {
        let operation: [String: String]
        switch change {
        case .makeDirectory(let path): operation = ["op": "mkdir", "path": path]
        case .rename(let path, let to): operation = ["op": "rename", "path": path, "to": to]
        case .remove(let path): operation = ["op": "delete", "path": path]
        }
        guard validBranch(branch), validID(base), operation["path"].map(validPath) == true,
              operation["to"].map(validPath) ?? true else { throw AstraError("Invalid change.") }
        let reply: Head = try await json("apply", post: [
            "branch": branch, "base": base, "ops": [operation], "message": "Update Finder files"
        ])
        guard validID(reply.commit) else { throw AstraError("Unexpected change receipt.") }
        return reply.commit
    }

    func history(_ commit: String) async throws -> [Revision] {
        let result: Log = try await json("log", ["ref": commit, "limit": "40"])
        guard !result.commits.isEmpty, !validID(commit) || result.commits.first?.id == commit,
              result.commits.allSatisfy({ validID($0.id) }) else { throw AstraError("Invalid history.") }
        return result.commits
    }

    func fork(commit: String, name: String) async throws {
        guard validBranch(name) else { throw AstraError("Use a short branch name with letters, numbers, dots, dashes or underscores.") }
        let result: Head = try await json("fork", post: ["base": commit, "branch": name])
        guard result.commit == commit else { throw AstraError("Unexpected branch revision.") }
    }

    func read(_ entry: RemoteFile, commit: String, range: Range<Int64>) async throws -> Data {
        guard let size = entry.size, validID(commit), 0 <= range.lowerBound, range.upperBound <= size,
              range.count <= Self.block else { throw AstraError("Invalid read range.") }
        if range.isEmpty { return Data() }
        let span = "\(range.lowerBound)-\(range.upperBound - 1)"
        var req = request(origin.file(entry.path, commit: commit))
        req.setValue("bytes=" + span, forHTTPHeaderField: "Range")
        return try await Response(limit: range.count, expected: 206, span: "bytes \(span)/\(size)", commit: commit).receive(req)
    }

    // Use a private adjacent temporary file. A final link publishes completed
    // bytes, and atomically refuses any replacement or race at the destination.
    func save(_ item: RemoteFile, commit: String, destination: URL,
              progress: @escaping @Sendable (Int64) -> Void) async throws {
        guard let size = item.size else { throw AstraError("Choose a regular file.") }
        var info = stat()
        guard Darwin.lstat(destination.path, &info) < 0, errno == ENOENT else {
            throw AstraError("Choose a new name in an accessible folder before downloading.")
        }
        let temp = destination.deletingLastPathComponent().appendingPathComponent(".astra-" + UUID().uuidString)
        let fd = Darwin.open(temp.path, O_CREAT | O_EXCL | O_NOFOLLOW | O_WRONLY, 0o600)
        guard fd >= 0 else { throw AstraError("Cannot write in the selected folder.") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close(); try? FileManager.default.removeItem(at: temp) }
        var offset: Int64 = 0
        while offset < size {
            try Task.checkCancellation()
            let count = min(Int64(Self.block), size - offset)
            let bytes = try await read(item, commit: commit, range: offset..<(offset + count))
            try handle.write(contentsOf: bytes)
            offset += count
            progress(offset)
        }
        try handle.synchronize()
        try Task.checkCancellation()
        guard Darwin.link(temp.path, destination.path) == 0 else {
            throw AstraError("Could not save the file. Choose a new name on a local disk.")
        }
    }

    func upload(_ local: URL, remote: String, branch: String, base: String, limit: Int64,
                movingFrom source: String? = nil, message: String? = nil,
                progress: @escaping @Sendable (Int64, Int64, Bool) -> Void) async throws -> String {
        guard validPath(remote), validBranch(branch), validID(base) else { throw AstraError("Invalid upload target.") }
        if let source, !validPath(source) || source.utf8.elementsEqual(remote.utf8) {
            throw AstraError("Invalid move source.")
        }
        let fd = Darwin.open(local.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw AstraError("Could not open the selected file.") }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_size <= limit else {
            throw AstraError("Choose a regular file within the gateway upload limit.")
        }
        let size = Int64(info.st_size)
        var hash = SHA256()
        var read: Int64 = 0
        repeat {
            try Task.checkCancellation()
            guard let block = try file.read(upToCount: 1 << 20), !block.isEmpty else { break }
            hash.update(data: block)
            read += Int64(block.count)
            if read & ((16 << 20) - 1) == 0 { progress(read, size, true) }
            guard read <= size else { throw AstraError("The source file changed.") }
        } while read < size
        guard read == size else { throw AstraError("The source file changed.") }
        var spec: [String: Any] = ["branch": branch, "base": base, "path": remote, "size": size,
                                   "sha256": digestString(hash.finalize()), "message": message ?? ("Upload " + local.lastPathComponent)]
        if let source { spec["move_from"] = source }
        let start: Stage = try await json("uploads", post: spec)
        guard start.matches(remote, from: source), validID(start.id, count: 32), (1...Self.block).contains(start.chunk_size),
              (0...size).contains(start.offset),
              start.commit.map({ validID($0) && $0 != base && start.offset == size }) ?? true
        else { throw AstraError("Invalid upload session.") }
        let route = "uploads/" + start.id
        try file.seek(toOffset: UInt64(start.offset))
        var offset = start.offset
        progress(offset, size, false)
        while offset < size {
            try Task.checkCancellation()
            let n = Int(min(size - offset, Int64(start.chunk_size)))
            guard let block = try file.read(upToCount: n), block.count == n else { throw AstraError("The source file changed.") }
            var req = request(origin.endpoint(route, ["offset": String(offset)]), method: "PUT", timeout: 90)
            req.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
            req.setValue(digestString(SHA256.hash(data: block)), forHTTPHeaderField: "X-Astra-SHA256")
            req.httpBody = block
            let reply = try await Response(limit: 4096, expected: 200, span: nil).receive(req)
            let next = try JSONDecoder().decode(Stage.self, from: reply)
            offset += Int64(n)
            guard next.matches(remote, from: source), next.id == start.id, next.offset == offset,
                  next.commit == nil, next.chunk_size == start.chunk_size
            else { throw AstraError("Unexpected upload acknowledgement.") }
            progress(offset, size, false)
        }
        try Task.checkCancellation()
        let result: Stage = try await json(route + "/commit", post: [:], timeout: 1230)
        guard result.matches(remote, from: source), result.id == start.id,
              result.offset == size, let id = result.commit, validID(id), id != base
        else { throw AstraError("Check the branch for the result of this upload.") }
        return id
    }
}
