import Darwin
import Foundation

extension AstraFetchHandler {
    /// Optional restart hook. Call once for a quiescent domain, before
    /// accepting requests and with no live or pending system handoffs.
    /// Never run this as a periodic cleanup task.
    @discardableResult
    static func reclaimAfterRestart(in directory: URL) throws -> Int {
        guard directory.isFileURL else { throw CocoaError(.fileReadNoPermission) }
        let fd = Darwin.open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw CocoaError(.fileReadNoPermission) }
        guard let stream = fdopendir(fd) else {
            Darwin.close(fd)
            throw CocoaError(.fileReadUnknown)
        }
        defer { closedir(stream) }
        let prefix = "astra-fetch-"
        var count = 0
        while true {
            errno = 0
            guard let row = readdir(stream) else {
                guard errno == 0 else { throw CocoaError(.fileReadUnknown) }
                return count
            }
            let name = withUnsafeBytes(of: row.pointee.d_name) {
                String(decoding: $0.prefix(Int(row.pointee.d_namlen)), as: UTF8.self)
            }
            guard name.hasPrefix(prefix), let id = UUID(uuidString: String(name.dropFirst(prefix.count))),
                  name == prefix + id.uuidString else { continue }
            var info = stat()
            guard fstatat(fd, name, &info, AT_SYMLINK_NOFOLLOW) == 0 else {
                if errno == ENOENT { continue }
                throw CocoaError(.fileReadUnknown)
            }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(),
                  info.st_mode & 0o777 == 0o600, info.st_nlink == 1 else { continue }
            if unlinkat(fd, name, 0) == 0 { count += 1 }
            else if errno != ENOENT { throw CocoaError(.fileWriteUnknown) }
        }
    }
}
