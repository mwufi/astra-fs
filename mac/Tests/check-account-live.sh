#!/bin/bash
# Start and cancel one disposable sign-in against an explicitly supplied HTTPS origin.
set -euo pipefail
umask 077
root="$(cd "$(dirname "$0")/../.." && pwd -P)"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/astra-login.XXXXXXXX")"
trap 'rm -rf "$scratch"' EXIT
origin="$scratch/origin"
printf '%s\n' "${ASTRA_SERVICE_ORIGIN:?Provide the HTTPS origin used to build the app}" > "$origin"
mkdir "$scratch"/{home,tmp,cache}
isolated=(/usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin LANG=en_US.UTF-8
          HOME="$scratch/home" CFFIXED_USER_HOME="$scratch/home" TMPDIR="$scratch/tmp/"
          CLANG_MODULE_CACHE_PATH="$scratch/cache")
cat > "$scratch/Smoke.swift" <<'SWIFT'
import Foundation

@main enum Smoke {
    struct Options: Decodable {
        struct Request: Decodable {
            let rpId: String
            let challenge: String
            let userVerification: String
        }
        let options: Request
    }

    static func handoff(_ url: URL, service: AstraService, id: String, challenge: AccountChallenge) async throws {
        guard url.absoluteString == service.origin + "/sign-in#" + id, challenge.state == .login,
              let page = URL(string: service.origin + "/sign-in") else { throw AccountIssue.service }
        // Never send the fragment in a URL. Fetch the page without executing it.
        let config = AccountHTTP.configuration()
        let session = URLSession(configuration: config, delegate: AccountHTTP(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let (bytes, reply) = try await session.bytes(from: page)
        guard let http = reply as? HTTPURLResponse, http.url == page, http.statusCode == 200,
              http.mimeType == "text/html", http.value(forHTTPHeaderField: "Referrer-Policy") == "no-referrer",
              http.value(forHTTPHeaderField: "Cache-Control")?.contains("no-store") == true
        else { throw AccountIssue.service }
        var html = Data()
        for try await byte in bytes {
            guard html.count < 32_768 else { throw AccountIssue.service }
            html.append(byte)
        }
        guard String(decoding: html, as: UTF8.self).contains(#"src="/app.js""#) else { throw AccountIssue.service }
        print("PASS browser handoff and sign-in page (200)")

        var request = URLRequest(url: URL(string: service.origin + "/v1/browser/options")!, timeoutInterval: 10)
        request.httpMethod = "POST"
        request.httpShouldHandleCookies = false
        request.setValue(service.origin, forHTTPHeaderField: "Origin")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["id": id])
        let (status, data) = try await AccountHTTP.send(request)
        let decoder = JSONDecoder()
        guard status == 200, try decoder.decode(AccountChallenge.self, from: data) == challenge
        else { throw AccountIssue.service }
        let options = try decoder.decode(Options.self, from: data).options
        guard options.rpId == page.host, !options.challenge.isEmpty, options.userVerification == "required"
        else { throw AccountIssue.service }
        print("PASS matching browser code, expiry, relying party and required verification (200)")
    }

    static func run(_ service: AstraService) async throws {
        let api = AccountAPI(service: service)
        let verifier = try AstraService.verifier()
        do {
            let (challenge, page) = try await api.begin(verifier: verifier, invitation: nil)
            print("PASS native invitation-free device login request (200)")
            try await handoff(page, service: service, id: AstraService.digest(verifier), challenge: challenge)
            try await api.cancel(verifier: verifier)
            print("PASS native cancellation (200)")
        } catch {
            do { try await api.cancel(verifier: verifier) }
            catch AccountIssue.expired {}
            catch { print("WARN cancellation unconfirmed. The disposable request will expire.") }
            throw error
        }
        do {
            try await api.cancel(verifier: verifier)
            throw AccountIssue.service
        } catch AccountIssue.expired {
            print("PASS second cancellation reports request gone (410)")
        }
    }

    static func main() async {
        do {
            let text = try String(contentsOfFile: CommandLine.arguments[1], encoding: .utf8)
            guard let service = AstraService(text.trimmingCharacters(in: .whitespacesAndNewlines))
            else { throw AccountIssue.service }
            try await run(service)
        } catch {
            // Do not print URLs, headers, response bodies, credentials or device identifiers.
            print("FAIL native sign-in smoke")
            exit(1)
        }
    }
}
SWIFT
"${isolated[@]}" xcrun --sdk macosx swiftc -swift-version 5 -warnings-as-errors -parse-as-library \
    -target "$(uname -m)-apple-macosx14.0" "$root"/mac/App/{WorkspaceAPI,AstraAccount,AccountAPI}.swift \
    "$scratch/Smoke.swift" -o "$scratch/smoke"
"${isolated[@]}" "$scratch/smoke" "$origin" 2>/dev/null
