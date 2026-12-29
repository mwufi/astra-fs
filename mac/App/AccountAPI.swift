import Foundation

// No browser cookies, stored HTTP credentials, alternate hosts, response
// caches, or following redirects (including redirects to another API path).
final class AccountHTTP: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust
                          ? .performDefaultHandling : .cancelAuthenticationChallenge, nil)
    }

    static func configuration() -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.urlCredentialStorage = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.timeoutIntervalForResource = 15
        return configuration
    }

    static func send(_ request: URLRequest) async throws -> (Int, Data) {
        let session = URLSession(configuration: configuration(), delegate: AccountHTTP(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (stream, response) = try await session.bytes(for: request)
        guard let http = response as? HTTPURLResponse, response.url == request.url else { throw AccountIssue.service }
        guard (200...299).contains(http.statusCode) else { return (http.statusCode, Data()) }
        guard http.mimeType?.lowercased() == "application/json", http.expectedContentLength <= 8192
        else { throw AccountIssue.service }
        var data = Data()
        for try await byte in stream {
            guard data.count < 8192 else { throw AccountIssue.service }
            data.append(byte)
        }
        return (http.statusCode, data)
    }
}

struct AccountChallenge: Decodable, Equatable, Sendable {
    enum Mode: String, Decodable, Sendable { case register, login }
    let code: String
    let state: Mode
    let expires: Int64
    let interval: Int
}

struct AccountIdentity: Decodable, Equatable, Sendable {
    let account: String
    let expires: Int64
}

struct AccountAPI: Sendable {
    typealias Send = @Sendable (URLRequest) async throws -> (Int, Data)
    let service: AstraService
    var send: Send = { try await AccountHTTP.send($0) }
    var now: @Sendable () -> Int64 = { Int64(Date().timeIntervalSince1970) }
    var wait: @Sendable (Int) async throws -> Void = { try await Task.sleep(for: .seconds($0)) }

    private enum Route: String { case device, poll, session, logout, cancel = "device/cancel" }
    private struct Acknowledgement: Decodable { let ok: Bool }

    private func post(_ route: Route, fields: [String: String] = [:], token: String? = nil,
                      registering: Bool = false) async throws -> (Int, Data) {
        try Task.checkCancellation()
        let url = URL(string: service.origin + "/v1/" + route.rawValue)!
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        request.httpMethod = "POST"
        request.httpShouldHandleCookies = false
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        request.setValue("*", forHTTPHeaderField: "Accept-Language")
        request.setValue("AstraFS", forHTTPHeaderField: "User-Agent")
        if let token {
            guard validID(token) else { throw AccountIssue.keychain }
            request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        }
        request.httpBody = try JSONEncoder().encode(fields)
        let reply: (Int, Data)
        do {
            // Let /device finish before the cancellation reaches the worker.
            // If /poll already issued a token the caller needs it for logout.
            if route == .device || route == .poll {
                reply = try await Task { [request] in try await send(request) }.value
            } else {
                reply = try await send(request)
            }
        } catch let error as AccountIssue { throw error }
        catch {
            try Task.checkCancellation()
            throw AccountIssue.offline
        }
        if route != .poll { try Task.checkCancellation() }
        switch reply.0 {
        case 200,
             202 where route == .poll:
            guard reply.1.count <= 8192 else { throw AccountIssue.service }
            return reply
        case 409 where route == .cancel: throw AccountIssue.alreadyApproved
        case 429: throw AccountIssue.busy
        case 401, 403, 404, 410:
            if reply.0 == 403 && (fields["invite"] != nil || registering) { throw AccountIssue.invalidInvite }
            if route == .session || route == .logout {
                throw [401, 403, 410].contains(reply.0) ? AccountIssue.expiredSession : AccountIssue.service
            }
            throw reply.0 == 410 ? AccountIssue.expired : AccountIssue.denied
        default: throw AccountIssue.service
        }
    }

    private func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        guard let result = try? JSONDecoder().decode(type, from: data) else { throw AccountIssue.service }
        return result
    }

    func begin(verifier: String, invitation: AccountInvitation?) async throws -> (AccountChallenge, URL) {
        guard validID(verifier) else { throw AccountIssue.random }
        let id = AstraService.digest(verifier)
        var fields = ["id": id]
        fields["invite"] = invitation?.code
        let (_, data) = try await post(.device, fields: fields)
        let challenge = try decode(AccountChallenge.self, from: data)
        guard challenge.code.utf8.count == 6, challenge.code.utf8.allSatisfy({ (48...57).contains($0) }),
              challenge.interval == 3, challenge.state == .login || invitation != nil
        else { throw AccountIssue.service }
        guard challenge.expires > now() else { throw AccountIssue.expired }
        return (challenge, URL(string: service.origin + "/sign-in#" + id)!)
    }

    private func identity(_ data: Data) throws -> AccountIdentity {
        let identity = try decode(AccountIdentity.self, from: data)
        guard validID(identity.account, count: 32) else { throw AccountIssue.service }
        guard identity.expires > now() else { throw AccountIssue.expiredSession }
        return identity
    }

    func poll(verifier: String, challenge: AccountChallenge) async throws -> (AccountIdentity, String) {
        struct Pending: Decodable { let pending: Bool }
        struct Authorized: Decodable { let token: String }
        while now() < challenge.expires {
            try Task.checkCancellation()
            try await wait(challenge.interval)
            guard now() < challenge.expires else { break }
            let (status, data) = try await post(.poll, fields: ["verifier": verifier],
                                                registering: challenge.state == .register)
            if status == 202 {
                guard try decode(Pending.self, from: data).pending else { throw AccountIssue.service }
                continue
            }
            let token = try decode(Authorized.self, from: data).token
            guard validID(token) else { throw AccountIssue.service }
            return (try identity(data), token)
        }
        throw AccountIssue.expired
    }

    func session(_ token: String) async throws -> AccountIdentity {
        let (_, data) = try await post(.session, token: token)
        return try identity(data)
    }

    func cancel(verifier: String) async throws {
        guard validID(verifier) else { throw AccountIssue.random }
        let (_, data) = try await post(.cancel, fields: ["verifier": verifier])
        guard try decode(Acknowledgement.self, from: data).ok else { throw AccountIssue.service }
    }

    func logout(_ token: String) async throws {
        let (_, data) = try await post(.logout, token: token)
        guard try decode(Acknowledgement.self, from: data).ok else { throw AccountIssue.service }
    }
}
