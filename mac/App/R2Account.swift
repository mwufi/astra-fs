import CryptoKit
import Foundation
import Security

struct R2Failure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

struct R2Location: Codable, Hashable, Identifiable, Sendable {
    let endpoint: String
    let bucket: String
    let prefix: String

    var id: String {
        let namespace = [endpoint, bucket, prefix].joined(separator: "\n")
        return SHA256.hash(data: Data(namespace.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    var home: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Astra FS/R2/\(id)", isDirectory: true)
    }

    var display: String { "\(bucket)/\(prefix)" }

    init(address: String, bucket: String, prefix: String) throws {
        let text = address.trimmingCharacters(in: .whitespacesAndNewlines)
        let supplied = bucket.trimmingCharacters(in: .whitespacesAndNewlines)
        let path = prefix.trimmingCharacters(in: .whitespacesAndNewlines)
        let raw = text.wholeMatch(of: #/[a-fA-F0-9]{32}/#) != nil
            ? "https://\(text).r2.cloudflarestorage.com" : text
        guard let url = URLComponents(string: raw),
              url.scheme?.lowercased() == "https", let host = url.host?.lowercased(),
              host.wholeMatch(of: #/[0-9a-f]{32}(?:\.(?:eu|us|fedramp))?\.r2\.cloudflarestorage\.com/#) != nil,
              url.user == nil, url.password == nil, url.port == nil, url.query == nil, url.fragment == nil,
              url.percentEncodedPath.wholeMatch(of: #/(?:/[a-z0-9-]+)?/?/#) != nil else {
            throw R2Failure("Enter a Cloudflare account ID or an HTTPS R2 S3 endpoint with an optional bucket name.")
        }
        let embedded = url.percentEncodedPath.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard supplied.isEmpty || embedded.isEmpty || supplied == embedded else {
            throw R2Failure("The bucket name differs from the bucket in the URL.")
        }
        let name = supplied.isEmpty ? embedded : supplied
        guard name.wholeMatch(of: #/[a-z0-9][a-z0-9-]{1,61}[a-z0-9]/#) != nil else {
            throw R2Failure("Enter a bucket name with 3 to 63 lowercase letters, digits or dashes.")
        }
        guard !path.isEmpty, path.utf8.count <= 512,
              path.split(separator: "/", omittingEmptySubsequences: false).allSatisfy({
                  $0 != "." && $0 != ".." && $0.wholeMatch(of: #/[A-Za-z0-9._-]+/#) != nil
              }) else {
            throw R2Failure("Use a prefix such as astra or projects/astra without a trailing slash.")
        }
        endpoint = "https://\(host)"
        self.bucket = name
        self.prefix = path
    }

    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        try self.init(address: fields.decode(String.self, forKey: .endpoint),
                      bucket: fields.decode(String.self, forKey: .bucket),
                      prefix: fields.decode(String.self, forKey: .prefix))
    }
}

struct R2Secret: Codable, Sendable {
    let accessKeyId: String
    let secretAccessKey: String
    let sessionToken: String

    init(id: String, secret: String, session: String = "") throws {
        accessKeyId = id.trimmingCharacters(in: .whitespacesAndNewlines)
        secretAccessKey = secret.trimmingCharacters(in: .whitespacesAndNewlines)
        sessionToken = session.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !accessKeyId.isEmpty, !secretAccessKey.isEmpty,
              accessKeyId.utf8.count <= 256, secretAccessKey.utf8.count <= 512, sessionToken.utf8.count <= 8192,
              [accessKeyId, secretAccessKey, sessionToken].allSatisfy({
                  $0.utf8.allSatisfy { 33...126 ~= $0 }
              }) else { throw R2Failure("Check the R2 Access Key ID and Secret Access Key for missing values or spaces.") }
    }

    func request(_ location: R2Location, initialize: Bool = false) throws -> Data {
        let fields: [String: Any] = [
            "endpoint": location.endpoint, "bucket": location.bucket, "prefix": location.prefix,
            "accessKeyId": accessKeyId, "secretAccessKey": secretAccessKey,
            "sessionToken": sessionToken, "initialize": initialize
        ]
        return try JSONSerialization.data(withJSONObject: fields) + Data([10])
    }
}

struct SavedR2 {
    var defaults = UserDefaults.standard
    private let key = "privateR2Profiles"

    var all: [R2Location] {
        guard let data = defaults.data(forKey: key) else { return [] }
        return (try? JSONDecoder().decode([R2Location].self, from: data)) ?? []
    }

    func update(_ location: R2Location, keep: Bool) throws {
        var list = all.filter { $0 != location }
        if keep { list.insert(location, at: 0) }
        defaults.set(try JSONEncoder().encode(list), forKey: key)
    }
}

enum R2Keychain {
    private static func key(_ location: R2Location) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "dev.astrafs.desktop.r2",
         kSecAttrAccount as String: location.id,
         kSecAttrSynchronizable as String: false]
    }

    static func save(_ secret: R2Secret, for location: R2Location) throws {
        let query = key(location)
        var values: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(secret),
            kSecAttrLabel as String: "Astra FS · R2 · \(location.display)"
        ]
        let result = SecItemUpdate(query as CFDictionary, values as CFDictionary)
        if result == errSecSuccess { return }
        values.merge(query) { a, _ in a }
        values[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        guard result == errSecItemNotFound, SecItemAdd(values as CFDictionary, nil) == errSecSuccess else {
            throw R2Failure("Couldn’t save this R2 key in your login Keychain.")
        }
    }

    static func load(_ location: R2Location) throws -> R2Secret {
        var query = key(location)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data, let secret = try? JSONDecoder().decode(R2Secret.self, from: data) else {
            throw R2Failure("Couldn’t open this R2 key in your login Keychain. Unlock it or enter a new key.")
        }
        return secret
    }

    static func remove(_ location: R2Location) throws {
        let status = SecItemDelete(key(location) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw R2Failure("Keychain couldn’t remove the saved R2 key.")
        }
    }
}
