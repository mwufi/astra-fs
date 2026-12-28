import Foundation

struct WebDAV: Sendable {
    // NetFS uses the decoded final component as the Finder volume name.
    static let root = "/Astra%20FS/"
    private static let methods = ["DAV: 1", "Allow: OPTIONS, PROPFIND, HEAD, GET"]
    let snapshot: Snapshot
    let host: String
    let authorization: String

    func serve(_ request: Request, on client: Connection) throws {
        let headers = request.headers
        guard headers["host"] == host, headers["origin"] == nil else { throw HTTPError("403 Forbidden") }
        guard let presented = headers["authorization"], matches(presented) else {
            throw HTTPError("401 Unauthorized", ["WWW-Authenticate: Basic realm=\"Astra\""])
        }
        if request.method == "OPTIONS", request.target == "*" {
            return try client.headers("200 OK", fields: Self.methods)
        }
        let path = try decode(request.target)
        guard let entry = snapshot.entries[path], entry.kind != .link,
              entry.kind == .dir || !request.target.hasSuffix("/") else { throw HTTPError("404 Not Found") }
        switch request.method {
        case "OPTIONS":
            try client.headers("200 OK", fields: Self.methods)
        case "PROPFIND":
            let depth = headers["depth"] ?? "infinity"
            guard depth == "0" || depth == "1" else { throw HTTPError("403 Forbidden") }
            try properties(entry, includeChildren: depth == "1", on: client)
        case "GET", "HEAD":
            guard entry.kind == .file, let size = entry.size else { throw HTTPError("403 Forbidden") }
            try file(entry, size: size, range: headers["range"], head: request.method == "HEAD", on: client)
        default:
            throw HTTPError("405 Method Not Allowed", Self.methods)
        }
    }

    private func matches(_ provided: String) -> Bool {
        guard provided.utf8.count == authorization.utf8.count else { return false }
        var mismatch: UInt8 = 0
        for (lhs, rhs) in zip(provided.utf8, authorization.utf8) { mismatch |= lhs ^ rhs }
        return mismatch == 0
    }

    private func decode(_ target: String) throws -> String {
        guard target.hasPrefix(Self.root), !target.contains("?"), !target.contains("#") else { throw HTTPError() }
        if target == Self.root { return "" }
        var raw = target.dropFirst(Self.root.count)
        if raw.last == "/" { raw = raw.dropLast() }
        return try raw.split(separator: "/", omittingEmptySubsequences: false).map { component in
            guard let name = component.removingPercentEncoding, validComponent(name) else { throw HTTPError() }
            return name
        }.joined(separator: "/")
    }

    private static let dateFormat: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "EEE, dd MMM yyyy HH:mm:ss 'GMT'"
        return formatter
    }()

    private func modified(_ entry: Entry) -> String {
        Self.dateFormat.string(from: Date(timeIntervalSince1970: Double(entry.mtime) / 1e9))
    }

    private func properties(_ entry: Entry, includeChildren: Bool, on client: Connection) throws {
        var xml = "<?xml version=\"1.0\" encoding=\"UTF-8\"?><D:multistatus xmlns:D=\"DAV:\">"
        func append(_ item: Entry) throws {
            var href = Self.root + item.components.map(encoded).joined(separator: "/")
            if item.kind == .dir && !item.path.isEmpty { href += "/" }
            xml += "<D:response><D:href>\(href)</D:href><D:propstat><D:prop>"
            if item.kind == .dir {
                xml += "<D:resourcetype><D:collection/></D:resourcetype>"
            } else {
                xml += "<D:resourcetype/><D:getcontentlength>\(item.size!)</D:getcontentlength>"
                xml += "<D:getcontenttype>application/octet-stream</D:getcontenttype>"
            }
            xml += "<D:getlastmodified>\(modified(item))</D:getlastmodified>"
            xml += "<D:getetag>\"\(snapshot.commit)\"</D:getetag></D:prop>"
            xml += "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
            guard xml.utf8.count <= 64 * 1024 * 1024 else { throw HTTPError("507 Insufficient Storage") }
        }
        try append(entry)
        if includeChildren {
            for child in snapshot.children[entry.path] ?? [] { try append(child) }
        }
        xml += "</D:multistatus>"
        try client.headers("207 Multi-Status", length: Int64(xml.utf8.count),
                           fields: ["Content-Type: application/xml; charset=utf-8"])
        try client.write(Data(xml.utf8))
    }

    private func file(_ entry: Entry, size: Int64, range: String?, head: Bool, on client: Connection) throws {
        let bytes = try range.map { try Self.span($0, size: size) } ?? 0..<size
        var fields = ["Content-Type: application/octet-stream", "Accept-Ranges: bytes",
                      "Last-Modified: \(modified(entry))", "ETag: \"\(snapshot.commit)\""]
        if range != nil { fields.append("Content-Range: bytes \(bytes.lowerBound)-\(bytes.upperBound - 1)/\(size)") }
        let status = range == nil ? "200 OK" : "206 Partial Content"
        var cursor = bytes.lowerBound
        if head || bytes.isEmpty { return try client.headers(status, length: Int64(bytes.count), fields: fields) }
        // Finder often abandons a preview after the first few pages. Grow the
        // transfer only as the client continues accepting bytes.
        var window = 256 * 1024
        while cursor < bytes.upperBound {
            let end = cursor + min(Int64(window), bytes.upperBound - cursor)
            let data: Data
            do {
                data = try snapshot.read(entry, range: cursor..<end)
            } catch {
                if cursor == bytes.lowerBound { throw HTTPError("502 Bad Gateway") }
                throw FinderError.gateway
            }
            if cursor == bytes.lowerBound { try client.headers(status, length: Int64(bytes.count), fields: fields) }
            try client.write(data)
            cursor = end
            window = min(window * 2, Gateway.chunk)
        }
    }

    static func span(_ text: String, size: Int64) throws -> Range<Int64> {
        let badRange = HTTPError("416 Range Not Satisfiable", ["Content-Range: bytes */\(size)"])
        guard size > 0, text.hasPrefix("bytes=") else { throw badRange }
        let parts = text.dropFirst(6).split(separator: "-", omittingEmptySubsequences: false)
        guard parts.count == 2, parts.allSatisfy({ $0.utf8.allSatisfy { (48...57).contains($0) } }) else {
            throw badRange
        }
        if parts[0].isEmpty {
            guard let length = Int64(parts[1]), length > 0 else { throw badRange }
            return max(0, size - length)..<size
        }
        guard let start = Int64(parts[0]), start < size else { throw badRange }
        if parts[1].isEmpty { return start..<size }
        guard let last = Int64(parts[1]), last >= start else { throw badRange }
        return start..<(min(size - 1, last) + 1)
    }
}
