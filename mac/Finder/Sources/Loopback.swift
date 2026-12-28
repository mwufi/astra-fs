import Darwin
import Foundation

private func boundAddress<T>(_ address: inout sockaddr_in, _ body: (UnsafeMutablePointer<sockaddr>) -> T) -> T {
    withUnsafeMutablePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1, body)
    }
}

final class Loopback: Sendable {
    private let listener: Int32
    let host: String
    let password: String
    private let snapshot: Snapshot

    init(_ snapshot: Snapshot) throws {
        self.snapshot = snapshot
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw FinderError.socket }
        var address = sockaddr_in()
        var length = socklen_t(MemoryLayout.size(ofValue: address))
        address.sin_len = UInt8(length)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr = in_addr(s_addr: INADDR_LOOPBACK.bigEndian)
        guard boundAddress(&address, { bind(fd, $0, length) }) == 0, listen(fd, 16) == 0,
              boundAddress(&address, { getsockname(fd, $0, &length) }) == 0,
              fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 else {
            close(fd)
            throw FinderError.socket
        }
        listener = fd
        host = "127.0.0.1:\(UInt16(bigEndian: address.sin_port))"
        var entropy = [UInt8](repeating: 0, count: 32)
        arc4random_buf(&entropy, entropy.count)
        password = Data(entropy).base64EncodedString()
    }

    deinit { close(listener) }

    // This process serves exactly one snapshot. It exits when the mount goes away.
    func start() {
        let auth = "Basic " + Data("astra:\(password)".utf8).base64EncodedString()
        let service = WebDAV(snapshot: snapshot, host: host, authorization: auth)
        DispatchQueue.global().async { [self] in
            let slots = DispatchSemaphore(value: 8)
            while true {
                slots.wait()
                let client = accept(listener, nil, nil)
                if client < 0 {
                    slots.signal()
                    if errno == EINTR { continue }
                    return
                }
                DispatchQueue.global().async {
                    defer { close(client); slots.signal() }
                    var timeout = timeval(tv_sec: 10, tv_usec: 0)
                    let length = socklen_t(MemoryLayout.size(ofValue: timeout))
                    guard setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, length) == 0,
                          setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout, length) == 0 else { return }
                    let connection = Connection(client: client)
                    do {
                        let request = try connection.request()
                        try service.serve(request, on: connection)
                    } catch let error as HTTPError {
                        try? connection.headers(error.status, fields: error.fields)
                    } catch {
                        // Once a response has begun, close a broken stream without
                        // ever splicing an error response into the file contents.
                    }
                }
            }
        }
    }
}

struct HTTPError: Error {
    let status: String
    let fields: [String]

    init(_ status: String = "400 Bad Request", _ fields: [String] = []) {
        self.status = status
        self.fields = fields
    }
}

struct Request {
    let method: String
    let target: String
    let headers: [String: String]
}

struct Connection {
    let client: Int32

    func write(_ data: Data) throws {
        try data.withUnsafeBytes { bytes in
            var sent = 0
            while sent < bytes.count {
                let count = send(client, bytes.baseAddress! + sent, bytes.count - sent, 0)
                guard count > 0 else { throw FinderError.socket }
                sent += count
            }
        }
    }

    func headers(_ status: String, length: Int64 = 0, fields: [String] = []) throws {
        let lines = ["HTTP/1.1 \(status)", "Content-Length: \(length)", "Connection: close",
                     "Cache-Control: no-store", "X-Content-Type-Options: nosniff"] + fields
        try write(Data((lines.joined(separator: "\r\n") + "\r\n\r\n").utf8))
    }

    func request() throws -> Request {
        let deadline = DispatchTime.now() + 10
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        func receive() throws {
            guard DispatchTime.now() < deadline else { throw HTTPError() }
            let count = recv(client, &buffer, buffer.count, 0)
            guard count > 0 else { throw FinderError.socket }
            data.append(buffer, count: count)
        }

        let separator = Data("\r\n\r\n".utf8)
        while data.range(of: separator) == nil {
            guard data.count < 16384 else { throw HTTPError() }
            try receive()
        }
        guard let end = data.range(of: separator), end.upperBound <= 16384,
              let head = String(data: data[..<end.lowerBound], encoding: .ascii) else { throw HTTPError() }
        let lines = head.components(separatedBy: "\r\n")
        let first = lines[0].split(separator: " ", omittingEmptySubsequences: false)
        guard first.count == 3, first[2] == "HTTP/1.1" || first[2] == "HTTP/1.0" else { throw HTTPError() }
        var headers = [String: String]()
        for line in lines.dropFirst() {
            let fields = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
            let key = fields[0].lowercased()
            guard fields.count == 2, !key.isEmpty, headers[key] == nil,
                  key.utf8.allSatisfy({ $0 > 32 && $0 < 127 }),
                  fields[1].utf8.allSatisfy({ $0 == 9 || (32...126).contains($0) }) else { throw HTTPError() }
            headers[key] = fields[1].trimmingCharacters(in: .whitespaces)
        }
        guard headers["transfer-encoding"] == nil, headers["expect"] == nil,
              let count = Int(headers["content-length"] ?? "0"), (0...32768).contains(count),
              count == 0 || first[0] == "PROPFIND" else { throw HTTPError() }
        // Ignore the XML property selector. No parser, external entities or pipelining.
        while data.count - end.upperBound < count { try receive() }
        guard data.count - end.upperBound == count else { throw HTTPError() }
        return Request(method: String(first[0]), target: String(first[1]), headers: headers)
    }
}
