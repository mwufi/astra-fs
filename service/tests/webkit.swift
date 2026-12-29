// macOS with a current WebKit. Run: swift service/tests/webkit.swift
// Serve the real static assets only on loopback. No Safari profile, keychain,
// external service or actual passkey is involved. Stop at comparison and cancel.
import AppKit
import Network
import WebKit

let assets = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().appendingPathComponent("public")
let fixtureID = String(repeating: "a", count: 64)
let csp = "default-src 'none'; connect-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
let parameters = NWParameters.tcp
parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: .any)
let listener = try NWListener(using: parameters)
var origin = ""
var posts: [String] = []

func respond(_ connection: NWConnection, _ type: String, _ data: Data) {
    let fields = ["HTTP/1.1 200 OK", "Content-Type: \(type)", "Content-Length: \(data.count)",
                  "Connection: close", "Cache-Control: no-store", "Referrer-Policy: no-referrer",
                  "Content-Security-Policy: \(csp)", "X-Content-Type-Options: nosniff", "", ""]
    let reply = Data(fields.joined(separator: "\r\n").utf8) + data
    connection.send(content: reply, completion: .contentProcessed { _ in connection.cancel() })
}

func receive(_ connection: NWConnection, _ data: Data = Data()) {
    connection.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { next, _, _, _ in
        guard let next, !next.isEmpty, data.count + next.count <= 16_384 else { connection.cancel(); return }
        let request = data + next
        guard let end = request.range(of: Data("\r\n\r\n".utf8)) else { receive(connection, request); return }
        let lines = String(decoding: request[..<end.lowerBound], as: UTF8.self).components(separatedBy: "\r\n")
        let route = lines[0].split(separator: " ")
        guard route.count == 3 else { connection.cancel(); return }
        let path = String(route[1])
        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            let parts = line.split(separator: ":", maxSplits: 1)
            if parts.count == 2 { headers[parts[0].lowercased()] = parts[1].trimmingCharacters(in: .whitespaces) }
        }
        guard headers["host"] == "localhost:\(listener.port!.rawValue)" else { connection.cancel(); return }
        if route[0] == "GET" {
            let files = ["/sign-in": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript"),
                         "/ui.css": ("ui.css", "text/css"), "/icon.svg": ("icon.svg", "image/svg+xml")]
            guard let (file, type) = files[path] else { connection.cancel(); return }
            respond(connection, type, try! Data(contentsOf: assets.appendingPathComponent(file)))
            return
        }
        guard route[0] == "POST", let length = Int(headers["content-length"] ?? "") else { connection.cancel(); return }
        let data = request[end.upperBound...]
        if data.count < length { receive(connection, request); return }
        // A no-referrer POST can yield Origin: null in WebKit. The worker
        // would return 403, and the page would report an expired invitation.
        precondition(headers["origin"] == origin, "WebKit did not send the exact Origin")
        precondition(headers["referer"] == nil || headers["referer"] == origin + "/sign-in")
        precondition(headers["cookie"] == nil && headers["authorization"] == nil)
        precondition(headers["content-type"] == "application/json")
        let fields = try? JSONDecoder().decode([String: String].self, from: data)
        precondition(fields == ["id": fixtureID])
        posts.append(path)
        if path == "/v1/browser/options" {
            let options: [String: Any] = ["challenge": String(repeating: "A", count: 43), "rpId": "localhost",
                                         "userVerification": "required"]
            let payload: [String: Any] = ["options": options, "state": "login", "code": "007821",
                                          "expires": Int(Date().timeIntervalSince1970) + 300, "interval": 3]
            respond(connection, "application/json", try! JSONSerialization.data(withJSONObject: payload))
        } else {
            precondition(path == "/v1/browser/cancel")
            respond(connection, "application/json", Data(#"{"ok":true}"#.utf8))
        }
    }
}

let app = NSApplication.shared
_ = app.setActivationPolicy(.prohibited)
app.finishLaunching()
let config = WKWebViewConfiguration()
config.websiteDataStore = .nonPersistent()
let view = WKWebView(frame: NSRect(x: 0, y: 0, width: 940, height: 610), configuration: config)
listener.newConnectionHandler = { connection in
    connection.start(queue: .main)
    receive(connection)
}
listener.stateUpdateHandler = { state in
    if case .failed(let error) = state { fatalError("Local WebKit test listener failed: \(error)") }
    guard case .ready = state else { return }
    origin = "http://localhost:\(listener.port!.rawValue)"
    let url = URL(string: origin + "/sign-in#" + fixtureID)!
    view.load(URLRequest(url: url))
    Task { @MainActor in
        for _ in 0..<100 {
            try? await Task.sleep(for: .milliseconds(100))
            let status = try? await view.evaluateJavaScript("""
            (() => {
              if (!document.querySelector('#panel:not([hidden])')) return 'loading';
              if (location.search || location.hash) return 'URL not scrubbed';
              if (document.querySelector('#code').textContent === '007 821') {
                document.querySelector('#cancel').click();
                return 'cancelling';
              }
              return document.querySelector('#title').textContent;
            })()
            """) as? String
            switch status {
            case "Sign-in cancelled":
                precondition(posts == ["/v1/browser/options", "/v1/browser/cancel"])
                print("WebKit sign-in passed: scrubbed fragment, exact Origin, comparison and cancellation")
                listener.cancel()
                exit(0)
            case nil, "loading", "Checking your link", "cancelling", "Cancel sign-in": continue
            default: fatalError("Unexpected sign-in state: \(status!)")
            }
        }
        fatalError("Timed out waiting for WebKit sign-in")
    }
}
listener.start(queue: .main)
RunLoop.main.run()
