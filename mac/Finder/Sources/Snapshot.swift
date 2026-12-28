import CryptoKit
import Foundation

enum FinderError: Error {
    case configuration, gateway, invalidTree, previewName, sidebar, socket, mount(Int32), unmount(Int32)
}

private let unreserved = CharacterSet(charactersIn:
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

func encoded(_ string: String) -> String {
    string.addingPercentEncoding(withAllowedCharacters: unreserved)!
}

func validComponent(_ name: String) -> Bool {
    !name.isEmpty && name != "." && name != ".." && name.utf8.count <= 255 &&
        !name.utf8.contains { $0 < 32 || $0 == 127 || $0 == 47 || $0 == 92 }
}

struct Entry: Decodable, Sendable {
    enum Kind: String, Decodable { case dir, file, link }
    let path: String
    let kind: Kind
    let size: Int64?
    let mtime: Int64

    var components: [String] {
        path.utf8.split(separator: 47, omittingEmptySubsequences: false)
            .map { String(decoding: $0, as: UTF8.self) }
    }

    var needsPreviewDocument: Bool {
        guard kind == .file, let size else { return false }
        let suffix = path.suffix(4).lowercased()
        return size > 8 * 1024 * 1024 || [".mp4", ".m4v", ".mov"].contains(suffix)
    }
}

struct Snapshot: Sendable {
    private static func isCommit(_ ref: String) -> Bool {
        ref.utf8.count == 64 && ref.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    private struct Tree: Decodable {
        let commit: String
        let entries: [Entry]
    }

    let commit: String
    let entries: [String: Entry]
    let children: [String: [Entry]]
    let gateway: Gateway
    private let documents: [String: Data]

    init(gateway: Gateway, ref: String, safePreviews: Bool = false) throws {
        let bytes = try gateway.get("/v1/tree?ref=\(encoded(ref))")
        guard let tree = try? JSONDecoder().decode(Tree.self, from: bytes),
              Self.isCommit(tree.commit),
              !Self.isCommit(ref) || ref == tree.commit else { throw FinderError.invalidTree }

        var entries = [String: Entry]()
        var children = [String: [Entry]]()
        for entry in tree.entries {
            guard entry.path.utf8.count <= 4096, entries[entry.path] == nil,
                  entry.path.isEmpty ? entry.kind == .dir : entry.components.allSatisfy(validComponent),
                  entry.kind != .file || (entry.size ?? -1) >= 0 else { throw FinderError.invalidTree }
            entries[entry.path] = entry
        }
        if entries[""] == nil {
            entries[""] = Entry(path: "", kind: .dir, size: nil, mtime: 0)
        }
        // Reserve every original path before projecting so input order cannot
        // decide which file wins. Finder may look up a name with different case.
        func folded(_ path: String) -> String {
            path.folding(options: .caseInsensitive, locale: Locale(identifier: "en_US_POSIX"))
        }
        var reserved = safePreviews ? Set(entries.keys.map(folded)) : []
        var documents = [String: Data]()
        let suffix = ".astrafile"
        for source in tree.entries where !source.path.isEmpty {
            let components = source.components
            let parent = components.dropLast().joined(separator: "/")
            guard entries[parent]?.kind == .dir else { throw FinderError.invalidTree }
            var entry = source
            if safePreviews && source.needsPreviewDocument {
                let path = source.path + suffix
                guard path.utf8.count <= 4096, let name = components.last,
                      name.utf8.count + suffix.utf8.count <= 255,
                      reserved.insert(folded(path)).inserted else { throw FinderError.previewName }
                let body = try JSONSerialization.data(
                    withJSONObject: ["v": 1, "commit": tree.commit, "path": source.path],
                    options: [.sortedKeys, .withoutEscapingSlashes])
                entry = Entry(path: path, kind: .file, size: Int64(body.count), mtime: source.mtime)
                entries.removeValue(forKey: source.path)
                entries[path] = entry
                documents[path] = body
            } else if safePreviews && source.kind == .file && source.path.lowercased().hasSuffix(suffix) {
                // A raw workspace file must not impersonate a generated link.
                throw FinderError.previewName
            }
            if entry.kind != .link { children[parent, default: []].append(entry) }
        }
        self.gateway = gateway
        self.commit = tree.commit
        self.entries = entries
        self.children = children
        self.documents = documents
    }

    func read(_ entry: Entry, range: Range<Int64>) throws -> Data {
        guard entry.kind == .file, let size = entry.size, entries[entry.path]?.size == size,
              range.lowerBound >= 0, range.upperBound <= size, !range.isEmpty,
              range.count <= Gateway.chunk else { throw FinderError.gateway }
        if let document = documents[entry.path] {
            return document.subdata(in: Int(range.lowerBound)..<Int(range.upperBound))
        }
        let route = "/v1/file?ref=\(commit)&path=\(encoded(entry.path))"
        let span = "\(range.lowerBound)-\(range.upperBound - 1)"
        return try gateway.get(route, span: span, total: size, length: range.count, commit: commit)
    }
}

final class Gateway: Sendable {
    static let chunk = 4 * 1024 * 1024
    private let origin: String
    private let token: String
    private let session: URLSession
    private let tags = EntityTags()

    init(origin: String, token: String) throws {
        guard let parts = URLComponents(string: origin),
              let host = parts.percentEncodedHost?.lowercased(), !host.isEmpty,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              parts.percentEncodedPath == "" || parts.percentEncodedPath == "/",
              parts.scheme == "https" || (parts.scheme == "http" &&
                  ["127.0.0.1", "[::1]", "localhost"].contains(host)),
              !token.isEmpty, token.utf8.count <= 8192,
              token.utf8.allSatisfy({ (33...126).contains($0) }) else { throw FinderError.configuration }
        self.origin = origin.hasSuffix("/") ? String(origin.dropLast()) : origin
        self.token = token
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.urlCredentialStorage = nil
        if parts.scheme == "http" { configuration.connectionProxyDictionary = [:] }
        configuration.timeoutIntervalForRequest = 20
        configuration.timeoutIntervalForResource = 60
        session = URLSession(configuration: configuration)
    }

    deinit { session.invalidateAndCancel() }

    fileprivate func get(_ route: String, span: String? = nil, total: Int64 = 0,
                         length: Int = 32 * 1024 * 1024, commit: String? = nil) throws -> Data {
        guard let url = URL(string: origin + route) else { throw FinderError.configuration }
        var request = URLRequest(url: url)
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        if let span { request.setValue("bytes=\(span)", forHTTPHeaderField: "Range") }
        if let tag = tags.current(route) { request.setValue(tag, forHTTPHeaderField: "If-Match") }
        let transfer = Transfer(limit: length, expectedRange: span.map { "bytes \($0)/\(total)" })
        let (data, response) = try transfer.run(session.dataTask(with: request))
        if let commit {
            if let supplied = response.value(forHTTPHeaderField: "X-Astra-Commit"), supplied != commit {
                throw FinderError.gateway
            }
            if let digest = response.value(forHTTPHeaderField: "X-Astra-SHA256") {
                let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
                guard actual == digest else { throw FinderError.gateway }
            }
            try tags.check(response.value(forHTTPHeaderField: "ETag"), for: route)
        }
        return data
    }
}

private final class EntityTags: @unchecked Sendable {
    private let lock = NSLock()
    private var values = [String: String]()

    func current(_ route: String) -> String? { lock.withLock { values[route] } }

    func check(_ tag: String?, for route: String) throws {
        try lock.withLock {
            if let existing = values[route] {
                guard existing == tag else { throw FinderError.gateway }
            } else if let tag {
                guard (2...256).contains(tag.utf8.count), tag.first == "\"", tag.last == "\"",
                      tag.utf8.dropFirst().dropLast().allSatisfy({ $0 == 33 || (35...126).contains($0) })
                else { throw FinderError.gateway }
                values[route] = tag
            }
        }
    }
}

// Each transfer has one task. The serial session delegate queue owns the buffer
// until it signals the waiting socket worker. Reject oversize replies in flight.
private final class Transfer: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    let limit: Int
    let expectedRange: String?
    private let done = DispatchSemaphore(value: 0)
    private var data = Data()
    private var accepted = false

    init(limit: Int, expectedRange: String?) {
        self.limit = limit
        self.expectedRange = expectedRange
    }

    func run(_ task: URLSessionDataTask) throws -> (Data, HTTPURLResponse) {
        task.delegate = self
        task.resume()
        guard done.wait(timeout: .now() + 65) == .success else {
            task.cancel()
            throw FinderError.gateway
        }
        guard accepted, expectedRange == nil || data.count == limit,
              let response = task.response as? HTTPURLResponse else { throw FinderError.gateway }
        return (data, response)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                    completionHandler: @escaping @Sendable (URLSession.ResponseDisposition) -> Void) {
        if let http = response as? HTTPURLResponse,
           http.statusCode == (expectedRange == nil ? 200 : 206),
           (http.value(forHTTPHeaderField: "Content-Encoding") ?? "identity") == "identity",
           http.value(forHTTPHeaderField: "Content-Range") == expectedRange,
           http.expectedContentLength <= limit {
            accepted = true
        }
        completionHandler(accepted ? .allow : .cancel)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive bytes: Data) {
        if bytes.count > limit - data.count {
            accepted = false
            dataTask.cancel()
        } else {
            data.append(bytes)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if error != nil { accepted = false }
        done.signal()
    }
}
