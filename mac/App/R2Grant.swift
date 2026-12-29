import CryptoKit
import Foundation

/// R2's locally signed, temporary S3 credentials. Only the resulting session
/// goes through the transport. The Keychain secret stays in this process.
/// https://developers.cloudflare.com/r2/examples/authenticate-r2-temp-credentials/
enum R2Grant {
    static func issue(_ source: R2Secret, for location: R2Location,
                      writable: Bool = false, seconds: Int = 900,
                      now: Date = Date()) throws -> R2Secret {
        guard source.sessionToken.isEmpty, (60...3600).contains(seconds),
              let host = URL(string: location.endpoint)?.host,
              let account = host.split(separator: ".").first else {
            throw R2Failure("Use a saved R2 key and a lifetime of 60 through 3600 seconds.")
        }
        // The trailing slash matters. A grant for 'jobs/1' must exclude 'jobs/10'.
        let issued = Int(now.timeIntervalSince1970)
        let actions = ["GetObject", "HeadObject"] + (writable ? ["PutObject"] : [])
        let claims: [String: Any] = [
            "sub": String(account), "iss": source.accessKeyId, "aud": host,
            "iat": issued, "exp": issued + seconds, "bucket": location.bucket,
            "actions": actions, "paths": ["prefixPaths": [location.prefix + "/"], "objectPaths": []]
        ]
        func encoded(_ data: Data) -> String {
            data.base64EncodedString().replacingOccurrences(of: "+", with: "-")
                .replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
        }
        func part(_ object: [String: Any]) throws -> String {
            encoded(try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes]))
        }
        let payload = try part(["alg": "HS256", "typ": "JWT"]) + "." + part(claims)
        let signature = HMAC<SHA256>.authenticationCode(for: Data(payload.utf8),
                                                        using: SymmetricKey(data: Data(source.secretAccessKey.utf8)))
        let jwt = payload + "." + encoded(Data(signature))
        let secret = SHA256.hash(data: Data(jwt.utf8)).map { String(format: "%02x", $0) }.joined()
        return try R2Secret(id: source.accessKeyId, secret: secret,
                            session: Data(("jwt/" + jwt).utf8).base64EncodedString())
    }
}
