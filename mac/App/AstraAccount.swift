import CryptoKit
import Foundation
import LocalAuthentication
import Security

// The account API has no workspace, credentials or configurable transport in
// common with the gateway. Only the app bundle selects its production host.
struct AstraService: Equatable, Sendable {
    let origin: String

    init?(_ value: String) {
        guard value.wholeMatch(of: #/https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev/#) != nil else { return nil }
        origin = value
    }

    static var configured: Self? {
        (Bundle.main.infoDictionary?["AstraServiceOrigin"] as? String).flatMap(Self.init)
    }

    static func digest(_ value: String) -> String {
        digestString(SHA256.hash(data: Data(value.utf8)))
    }

    static func verifier() throws -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            throw AccountIssue.random
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }
}

enum AccountIssue: Error, Equatable {
    case random, invalidInvite, unsafeInvite, browser, expired, denied, offline, busy, service
    case keychain, expiredSession, localLogout, staleInvite, alreadyApproved, unconfirmedCancellation

    var message: String {
        switch self {
        case .random: return "Couldn’t start a secure sign-in. Try again."
        case .invalidInvite: return "This invitation expired or was already used. Request a new one or use an existing passkey."
        case .unsafeInvite: return "The invitation on this Mac is unreadable or isn’t private. Replace it or use an existing passkey."
        case .browser: return "Couldn’t open the browser. Check your default browser and try again."
        case .expired: return "This request expired or was cancelled. Start again for a new code."
        case .alreadyApproved: return "The browser already approved this request. This Mac stayed signed out. Close the sign-in tab."
        case .unconfirmedCancellation: return "Sign-in stopped on this Mac. Astra couldn’t confirm cancellation. Close the sign-in tab."
        case .denied: return "Sign-in wasn’t approved. Start again and check that the codes match."
        case .offline: return "Couldn’t reach Astra. Check your connection or open a workspace directly."
        case .busy: return "Too many attempts. Wait a moment before trying again."
        case .service: return "Couldn’t verify the reply from Astra. Try again later."
        case .keychain: return "Couldn’t access your Astra session. Unlock your login Keychain and try again."
        case .expiredSession: return "Your Astra session ended. Sign in again with your passkey."
        case .localLogout: return "Signed out on this Mac. Astra couldn’t confirm that the server session was revoked."
        case .staleInvite: return "Signed in. The invitation file changed or couldn’t be removed, so it was left in place."
        }
    }
}

struct AccountInvitation: Equatable, Sendable {
    let code: String
    private let device: dev_t
    private let inode: ino_t
    private let changed: timespec

    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.device == rhs.device && lhs.inode == rhs.inode && lhs.code == rhs.code &&
            lhs.changed.tv_sec == rhs.changed.tv_sec && lhs.changed.tv_nsec == rhs.changed.tv_nsec
    }

    struct Store: Sendable {
        let directory: URL
        let filename: String

        init(service: AstraService, directory: URL? = nil) {
            self.directory = directory ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
                .appendingPathComponent("Astra FS/SignIn", isDirectory: true)
            filename = AstraService.digest(service.origin) + ".invite"
        }

        private func openDirectory() throws -> Int32? {
            let fd = Darwin.open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW_ANY | O_CLOEXEC)
            if fd == -1 && errno == ENOENT { return nil }
            var info = stat()
            guard fd >= 0, fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0 else {
                if fd >= 0 { close(fd) }
                throw AccountIssue.unsafeInvite
            }
            return fd
        }

        private func read(_ fd: Int32, name: String) throws -> AccountInvitation? {
            let file = openat(fd, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC | O_NOCTTY)
            if file == -1 && errno == ENOENT { return nil }
            guard file >= 0 else { throw AccountIssue.unsafeInvite }
            defer { close(file) }
            var info = stat()
            guard fstat(file, &info) == 0, info.st_uid == geteuid(), info.st_nlink == 1,
                  info.st_mode & S_IFMT == S_IFREG, [0o400, 0o600].contains(info.st_mode & 0o7777),
                  (64...66).contains(info.st_size) else { throw AccountIssue.unsafeInvite }
            var bytes = [UInt8](repeating: 0, count: 67)
            let length = Darwin.read(file, &bytes, bytes.count)
            guard length == info.st_size, length == 64 || (length == 65 && bytes[64] == 10) ||
                    (length == 66 && bytes[64] == 13 && bytes[65] == 10),
                  let code = String(bytes: bytes.prefix(64), encoding: .ascii), validID(code) else {
                throw AccountIssue.unsafeInvite
            }
            return AccountInvitation(code: code, device: info.st_dev, inode: info.st_ino, changed: info.st_ctimespec)
        }

        func load() throws -> AccountInvitation? {
            guard let fd = try openDirectory() else { return nil }
            defer { close(fd) }
            return try read(fd, name: filename)
        }

        // Do not consume a replacement delivered while the browser was open.
        func consume(_ used: AccountInvitation) throws {
            guard let fd = try openDirectory() else { return }
            defer { close(fd) }
            guard let current = try read(fd, name: filename) else { return }
            let staged = ".consumed-" + UUID().uuidString
            guard current == used, renameatx_np(fd, filename, fd, staged, UInt32(RENAME_EXCL)) == 0
            else { throw AccountIssue.staleInvite }
            // An installer might replace the invitation between the check and
            // rename. Check the moved file itself before unlinking it. Rename
            // changes ctime, so compare its identity and secret here.
            guard let moved = try? read(fd, name: staged), moved.inode == used.inode,
                  moved.device == used.device, moved.code == used.code, unlinkat(fd, staged, 0) == 0 else {
                _ = renameatx_np(fd, staged, fd, filename, UInt32(RENAME_EXCL))
                throw AccountIssue.staleInvite
            }
        }
    }
}

protocol AccountVault: Sendable {
    func load(_ service: AstraService) async throws -> String?
    func save(_ token: String, for service: AstraService) async throws
    func remove(_ service: AstraService) async throws
}

actor AccountKeychain: AccountVault {
    private func item(_ service: AstraService) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "dev.astrafs.desktop.account",
         kSecAttrAccount as String: service.origin,
         kSecAttrSynchronizable as String: false]
    }

    func load(_ service: AstraService) throws -> String? {
        var query = item(service)
        // An automatic session check must never interrupt opening a saved drive.
        let context = LAContext()
        context.interactionNotAllowed = true
        query[kSecUseAuthenticationContext as String] = context
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var output: CFTypeRef?
        let result = SecItemCopyMatching(query as CFDictionary, &output)
        if result == errSecItemNotFound { return nil }
        guard result == errSecSuccess, let data = output as? Data,
              let token = String(data: data, encoding: .ascii), validID(token) else { throw AccountIssue.keychain }
        return token
    }

    func save(_ token: String, for service: AstraService) throws {
        guard validID(token) else { throw AccountIssue.keychain }
        let query = item(service)
        var values: [String: Any] = [kSecValueData as String: Data(token.utf8)]
        let result = SecItemUpdate(query as CFDictionary, values as CFDictionary)
        if result == errSecSuccess { return }
        values.merge(query) { a, _ in a }
        values[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        values[kSecAttrLabel as String] = "Astra FS account"
        guard result == errSecItemNotFound, SecItemAdd(values as CFDictionary, nil) == errSecSuccess
        else { throw AccountIssue.keychain }
    }

    func remove(_ service: AstraService) throws {
        let status = SecItemDelete(item(service) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw AccountIssue.keychain }
    }
}
