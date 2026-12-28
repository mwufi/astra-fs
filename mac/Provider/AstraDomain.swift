import Darwin
import FileProvider
import Foundation
import Security
import LocalAuthentication

/// The domain identifier is random. The Keychain is the only durable store
/// for the origin, token and branch. Never serialize this into the index.
struct AstraAccount: Codable, Sendable {
    let id: String
    private let endpoint, token: String
    let branch: String
    let access: Access

    init(id: String, origin: SessionOrigin, branch: String, access: Access) throws {
        self.id = id
        endpoint = origin.url.absoluteString
        token = origin.token
        self.branch = branch
        self.access = access
        _ = try checked(for: id)
    }

    func checked(for expected: String) throws -> WorkspaceAPI {
        guard id == expected, UUID(uuidString: id)?.uuidString == id,
              validBranch(branch), access.max_upload >= 0,
              access.subtree.map(validPath) ?? true,
              access.branch.map({ $0 == "*" || validBranch($0) }) ?? true else {
            throw NSFileProviderError(.notAuthenticated)
        }
        return try WorkspaceAPI(origin: SessionOrigin(address: endpoint, token: token))
    }
}

protocol AstraVault: Sendable {
    func save(_ account: AstraAccount) throws
    func load(_ id: String) throws -> AstraAccount
    func forget(_ id: String) throws
}

struct AstraKeychain: AstraVault {
    let group: String

    private func query(_ id: String) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecUseDataProtectionKeychain as String: true,
         kSecAttrAccessGroup as String: group,
         kSecAttrService as String: "dev.astrafs.locations.v1",
         kSecAttrAccount as String: id,
         kSecAttrSynchronizable as String: false]
    }

    func save(_ account: AstraAccount) throws {
        var item = query(account.id)
        item[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        item[kSecValueData as String] = try JSONEncoder().encode(account)
        guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else {
            throw AstraError("Cannot save this connection in the shared Keychain. Check the signing profile and unlock this Mac.")
        }
    }

    func load(_ id: String) throws -> AstraAccount {
        var item = query(id)
        item[kSecReturnData as String] = true
        item[kSecMatchLimit as String] = kSecMatchLimitOne
        let context = LAContext()
        context.interactionNotAllowed = true
        item[kSecUseAuthenticationContext as String] = context
        var result: CFTypeRef?
        guard SecItemCopyMatching(item as CFDictionary, &result) == errSecSuccess,
              let bytes = result as? Data,
              let account = try? JSONDecoder().decode(AstraAccount.self, from: bytes)
        else { throw NSFileProviderError(.notAuthenticated) }
        return account
    }

    func forget(_ id: String) throws {
        let status = SecItemDelete(query(id) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw AstraError("Unable to remove this Keychain entry.")
        }
    }
}

/// Only one extension may restore or write this domain's identity history.
/// Scope the lock to our own state directory, never to a user's document.
final class AstraDomainLease: Sendable {
    private let fd: Int32
    init(_ url: URL) throws {
        let file = Darwin.open(url.path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW)
        guard file >= 0 else { throw CocoaError(.fileReadNoPermission) }
        guard flock(file, LOCK_EX | LOCK_NB) == 0 else {
            Darwin.close(file)
            throw CocoaError(.fileLocking)
        }
        fd = file
    }
    deinit { Darwin.close(fd) }
}

/// A domain is never repointed. Changing server or branch gets a new UUID
/// and a new, unrelated set of File Provider identifiers.
struct AstraDomainStore: Sendable {
    let group: URL
    let vault: any AstraVault

    static func shared(_ bundle: Bundle = .main) throws -> Self {
        guard let name = bundle.object(forInfoDictionaryKey: "AstraAppGroup") as? String, !name.isEmpty,
              let key = bundle.object(forInfoDictionaryKey: "AstraKeychainGroup") as? String, !key.isEmpty,
              let root = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: name) else {
            throw AstraError("The Astra FS App Group is unavailable. Check both signing profiles.")
        }
        return Self(group: root, vault: AstraKeychain(group: key))
    }

    private func directory(_ id: String) throws -> URL {
        guard UUID(uuidString: id)?.uuidString == id else { throw NSFileProviderError(.notAuthenticated) }
        return group.appendingPathComponent("Astra-" + id, isDirectory: true)
    }

    func state(_ id: String) throws -> URL {
        let dir = try directory(id)
        var info = stat()
        guard lstat(dir.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR,
              info.st_uid == getuid(), (info.st_mode & 0o077) == 0 else {
            throw CocoaError(.fileReadNoPermission)
        }
        return dir.appendingPathComponent("index.json")
    }

    /// Called before adding a new system domain, never on extension launch.
    func prepare(_ origin: SessionOrigin, branch: String) async throws -> AstraAccount {
        guard validBranch(branch) else { throw AstraError("Use an Astra FS branch name.") }
        let id = UUID().uuidString
        let api = WorkspaceAPI(origin: origin)
        let account = try await AstraAccount(id: id, origin: origin, branch: branch, access: api.access())
        let tree = try await api.tree(branch)
        let index = try AstraProviderIndex(scope: id, ref: branch, tree: tree, access: account.access)
        let archive = try index.archive()
        try Task.checkCancellation()
        let dir = try directory(id)
        guard mkdir(dir.path, 0o700) == 0 else { throw CocoaError(.fileWriteUnknown) }
        do {
            let url = try state(id)
            try archive.write(to: url, options: .atomic)
            try vault.save(account)
            return account
        } catch {
            try? FileManager.default.removeItem(at: dir.appendingPathComponent("index.json"))
            _ = rmdir(dir.path)
            throw error
        }
    }

    /// The last callback may resume its caller just before releasing the lease.
    func afterRemoval(_ id: String) async throws {
        let deadline = ContinuousClock.now + .seconds(3)
        while true {
            do { return try forget(id) }
            catch let error as CocoaError where error.code == .fileLocking && ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(50))
            }
        }
    }

    /// Only for a rejected registration or after a confirmed removal.
    func forget(_ id: String) throws {
        let dir = try directory(id)
        let url = try state(id)
        let lease = try AstraDomainLease(dir)
        defer { withExtendedLifetime(lease) {} }
        try vault.forget(id)
        if unlink(url.path) != 0, errno != ENOENT { throw CocoaError(.fileWriteUnknown) }
        guard rmdir(dir.path) == 0 || errno == ENOENT else { throw CocoaError(.fileWriteUnknown) }
    }

    func open(_ id: String) throws -> (AstraAccount, WorkspaceAPI, AstraProviderIndex, URL, AstraDomainLease) {
        let url = try state(id)
        let lease = try AstraDomainLease(directory(id))
        var info = stat()
        guard lstat(url.path, &info) == 0, info.st_uid == geteuid(), info.st_mode & S_IFMT == S_IFREG,
              info.st_nlink == 1 else { throw CocoaError(.fileReadNoPermission) }
        let account = try vault.load(id)
        let api = try account.checked(for: id)
        let bytes = try Data(contentsOf: url)
        let index = try AstraProviderIndex(scope: id, ref: account.branch, archive: bytes, access: account.access)
        return (account, api, index, url, lease)
    }
}
