import Darwin
import Foundation

// Finder keeps an alias to this local folder, never to the session's loopback URL.
// Only the newly reserved child may be removed when a helper exits.
final class Sidebar {
    struct Slot {
        let url: URL
        let device: dev_t
        let inode: ino_t
        let lease: FileHandle

        var identity: [UInt8] { Array("\(url.lastPathComponent):\(device):\(inode)".utf8) }
    }

    let url: URL
    private let directory: Int32
    private var parentLease: FileHandle?
    private static let flags = O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW_ANY
    private static let marker = "dev.astrafs.finder.slot"
    private static let shortcut = "Connect to Astra FS.astradrive"
    private static let action = Data(#"{"action":"connect","v":1}"#.utf8)

    private static func privateDirectory(_ fd: Int32) throws -> stat {
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_mode & 0o777 == 0o700 else {
            throw FinderError.sidebar
        }
        // A named ACL can grant access even when the POSIX group/other bits are zero.
        if let acl = acl_get_fd_np(fd, ACL_TYPE_EXTENDED) {
            acl_free(UnsafeMutableRawPointer(acl))
            throw FinderError.sidebar
        }
        guard errno == ENOENT else { throw FinderError.sidebar }
        return info
    }

    init(lockParent: Bool = false) throws {
        #if ASTRA_FINDER_TEST
        // The desktop forwards NSHomeDirectory(), which can shorten /private/tmp
        // to /tmp. Never fall back to the real user home in a test build.
        let base = ProcessInfo.processInfo.environment["HOME"] ?? ""
        let path = base.hasPrefix("/tmp/") ? "/private" + base : base
        guard path.range(of: #"^/(private/tmp/astra-(drive|mount)|Users/[^/]+/\.astra-mount)-[A-Za-z0-9_-]+\z"#,
                         options: .regularExpression) != nil else {
            throw FinderError.sidebar
        }
        let home = URL(fileURLWithPath: path, isDirectory: true)
        #else
        // NetAuthSysAgent can deny mountpoints beneath Library/Application
        // Support. Use a dedicated private path on the user's local home disk.
        let home = URL(fileURLWithPath: NSHomeDirectory(), isDirectory: true)
        #endif
        var fd = open(home.path, Self.flags)
        guard fd >= 0 else { throw FinderError.sidebar }
        defer { if fd >= 0 { close(fd) } }
        var info = stat()
        var volume = statfs()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0,
              fstatfs(fd, &volume) == 0, volume.f_flags & UInt32(MNT_LOCAL) != 0 else {
            throw FinderError.sidebar
        }
        #if ASTRA_FINDER_TEST
        _ = try Self.privateDirectory(fd)
        #endif
        for component in [".astra-fs", "Sidebar", "Astra FS"] {
            if lockParent && component == "Astra FS" {
                // Cooperate with the Python helper before looking up a path
                // that may still be covered by a previous drive.
                let lease = dup(fd)
                guard lease >= 0 else { throw FinderError.sidebar }
                parentLease = FileHandle(fileDescriptor: lease, closeOnDealloc: true)
                guard flock(lease, LOCK_EX | LOCK_NB) == 0 else { throw FinderError.sidebar }
            }
            guard mkdirat(fd, component, 0o700) == 0 || errno == EEXIST else { throw FinderError.sidebar }
            let child = openat(fd, component, Self.flags)
            guard child >= 0 else { throw FinderError.sidebar }
            close(fd)
            fd = child
            guard try Self.privateDirectory(fd).st_dev == info.st_dev else { throw FinderError.sidebar }
        }
        // Use the actual path spelling the kernel will report in the mount table.
        var bytes = [UInt8](repeating: 0, count: Int(MAXPATHLEN))
        guard fcntl(fd, F_GETPATH, &bytes) == 0,
              let path = String(bytes: bytes.prefix(while: { $0 != 0 }), encoding: .utf8) else {
            throw FinderError.sidebar
        }
        url = URL(fileURLWithPath: path, isDirectory: true)
        directory = fd
        fd = -1
    }

    private init(url: URL, directory: Int32) {
        self.url = url
        self.directory = directory
    }

    deinit { close(directory) }

    // Publish complete bytes without ever replacing an existing local item.
    // Stage outside the visible folder so an interruption cannot leave a
    // partial document inside the user's Favorite.
    private func publishShortcut() throws {
        let stage = open(url.deletingLastPathComponent().path, Self.flags)
        guard stage >= 0 else { throw FinderError.sidebar }
        defer { close(stage) }
        _ = try Self.privateDirectory(stage)
        let name = ".connect-" + UUID().uuidString
        let fd = openat(stage, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW_ANY | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw FinderError.sidebar }
        defer { close(fd) }
        var original = stat()
        guard fstat(fd, &original) == 0 else { throw FinderError.sidebar }
        defer {
            var current = stat()
            if fstatat(stage, name, &current, AT_SYMLINK_NOFOLLOW) == 0,
               current.st_dev == original.st_dev, current.st_ino == original.st_ino {
                unlinkat(stage, name, 0)
            }
        }
        let count = Self.action.withUnsafeBytes { write(fd, $0.baseAddress, $0.count) }
        guard count == Self.action.count, fsync(fd) == 0 else { throw FinderError.sidebar }
        if renameatx_np(stage, name, directory, Self.shortcut, UInt32(RENAME_EXCL)) != 0 {
            guard errno == EEXIST else { throw FinderError.sidebar }
        } else if fsync(directory) != 0 || fsync(stage) != 0 {
            throw FinderError.sidebar
        }
    }

    private func verifyShortcut() throws {
        let fd = openat(directory, Self.shortcut, O_RDONLY | O_NOFOLLOW_ANY | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { throw FinderError.sidebar }
        defer { close(fd) }
        var info = stat()
        var named = stat()
        var bytes = [UInt8](repeating: 0, count: Self.action.count + 1)
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == geteuid(), info.st_nlink == 1, info.st_mode & 0o777 == 0o600,
              info.st_size == Self.action.count, read(fd, &bytes, bytes.count) == Self.action.count,
              bytes.dropLast().elementsEqual(Self.action),
              fstatat(directory, Self.shortcut, &named, AT_SYMLINK_NOFOLLOW) == 0,
              named.st_dev == info.st_dev, named.st_ino == info.st_ino else { throw FinderError.sidebar }
    }

    // The APFS directory bookmarked by Finder must always resolve. Mount
    // directly over the child so the offline action disappears when online.
    static func prepareDrive(active: (String) throws -> Bool) throws -> URL {
        let favorite = try Sidebar(lockParent: true)
        defer { favorite.parentLease = nil }
        let name = "Files"
        let point = favorite.url.appendingPathComponent(name, isDirectory: true)
        guard try !active(favorite.url.path), try !active(point.path) else { throw FinderError.sidebar }
        let old = try favorite.inspect(allowFiles: true)
        if old { try favorite.verifyShortcut() }
        let parent = favorite.directory
        guard mkdirat(parent, name, 0o700) == 0 || errno == EEXIST else { throw FinderError.sidebar }
        let fd = openat(parent, name, Self.flags)
        guard fd >= 0 else { throw FinderError.sidebar }
        let files = Sidebar(url: point, directory: fd)
        guard try privateDirectory(fd).st_dev == privateDirectory(parent).st_dev else {
            throw FinderError.sidebar
        }
        let found = try files.inspect()
        if old {
            // Migrate only the verified action. Never replace a local item.
            guard !found, renameatx_np(parent, shortcut, fd, shortcut, UInt32(RENAME_EXCL)) == 0,
                  fsync(fd) == 0, fsync(parent) == 0 else { throw FinderError.sidebar }
        } else if !found {
            try files.publishShortcut()
        }
        try files.verifyShortcut()
        return favorite.url
    }

    func prepare(active: @escaping (String) throws -> Bool) throws {
        if try !inspect(legacy: active) { try publishShortcut() }
        try verifyShortcut()
    }

    // Offer Finder only our shortcut, active volumes and optional Finder metadata.
    private func inspect(allowFiles: Bool = false, legacy: ((String) throws -> Bool)? = nil) throws -> Bool {
        let copy = dup(directory)
        guard copy >= 0 else { throw FinderError.sidebar }
        guard let stream = fdopendir(copy) else {
            close(copy)
            throw FinderError.sidebar
        }
        defer { closedir(stream) }
        var found = false
        while true {
            errno = 0
            guard let entry = readdir(stream) else {
                guard errno == 0 else { throw FinderError.sidebar }
                break
            }
            let name = withUnsafeBytes(of: entry.pointee.d_name) {
                String(decoding: $0.prefix(while: { $0 != 0 }), as: UTF8.self)
            }
            if name == "." || name == ".." { continue }
            if allowFiles && name == "Files" { continue }
            if name.utf8.elementsEqual(Self.shortcut.utf8) {
                found = true
                continue
            }
            if name == ".DS_Store" {
                var info = stat()
                guard fstatat(directory, name, &info, AT_SYMLINK_NOFOLLOW) == 0,
                      info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(),
                      info.st_nlink == 1, info.st_mode & 0o022 == 0 else { throw FinderError.sidebar }
                continue
            }
            guard let active = legacy, name.hasPrefix("Drive-"),
                  let id = UUID(uuidString: String(name.dropFirst(6))),
                  name == "Drive-" + id.uuidString else {
                throw FinderError.sidebar
            }
            if try !active(url.appendingPathComponent(name, isDirectory: true).path) {
                try recover(name)
            }
        }
        return found
    }

    private func lock(_ name: String) throws -> Slot {
        let fd = openat(directory, name, Self.flags)
        guard fd >= 0 else { throw FinderError.sidebar }
        let lease = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw FinderError.sidebar }
        let info = try Self.privateDirectory(fd)
        var parent = stat()
        guard fstat(directory, &parent) == 0, parent.st_dev == info.st_dev else { throw FinderError.sidebar }
        return Slot(url: url.appendingPathComponent(name, isDirectory: true),
                    device: info.st_dev, inode: info.st_ino, lease: lease)
    }

    // A crash can leave an empty local mountpoint after the OS removes the
    // volume. Require the original identity, an unused lock and an empty slot.
    private func recover(_ name: String) throws {
        let slot = try lock(name)
        var bytes = [UInt8](repeating: 0, count: slot.identity.count)
        let count = fgetxattr(slot.lease.fileDescriptor, Self.marker, &bytes, bytes.count, 0, 0)
        guard count == bytes.count, bytes == slot.identity, release(slot) else { throw FinderError.sidebar }
    }

    func reserve() throws -> Slot {
        // A queued document-open request must never match a later snapshot,
        // even when both snapshots contain a file with the same relative path.
        for _ in 0..<8 {
            let name = "Drive-" + UUID().uuidString
            if mkdirat(directory, name, 0o700) != 0 {
                if errno == EEXIST { continue }
                throw FinderError.mount(errno)
            }
            let slot = try lock(name)
            do {
                let check = open(slot.url.path, Self.flags)
                guard check >= 0 else { throw FinderError.sidebar }
                defer { close(check) }
                let named = try Self.privateDirectory(check)
                guard named.st_dev == slot.device, named.st_ino == slot.inode else { throw FinderError.sidebar }
                let result = slot.identity.withUnsafeBytes {
                    fsetxattr(check, Self.marker, $0.baseAddress, $0.count, 0, XATTR_CREATE)
                }
                guard result == 0 else { throw FinderError.sidebar }
                return slot
            } catch {
                release(slot)
                throw error
            }
        }
        throw FinderError.mount(EEXIST)
    }

    @discardableResult
    func release(_ slot: Slot) -> Bool {
        defer { withExtendedLifetime(slot.lease) {} }
        var current = stat()
        let name = slot.url.lastPathComponent
        guard fstatat(directory, name, &current, AT_SYMLINK_NOFOLLOW) == 0,
              current.st_dev == slot.device, current.st_ino == slot.inode else { return false }
        return unlinkat(directory, name, AT_REMOVEDIR) == 0
    }
}
