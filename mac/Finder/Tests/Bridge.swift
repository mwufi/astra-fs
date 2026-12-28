import Darwin
import Foundation

// Test-only protocol. Share the ephemeral WebDAV credential over a private pipe.
@main
struct TestBridge {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        #if ASTRA_FINDER_TEST
        if CommandLine.arguments.dropFirst() == ["--slots"] {
            do { try checkSlots() } catch { exit(1) }
            return
        }
        if CommandLine.arguments.dropFirst() == ["--hold-slot"] {
            do {
                let folder = try Sidebar()
                let slot = try folder.reserve()
                defer { folder.release(slot) }
                FileHandle.standardOutput.write(Data((slot.url.lastPathComponent + "\n").utf8))
                _ = readLine()
            } catch { exit(1) }
            return
        }
        #endif
        guard isatty(STDOUT_FILENO) == 0, let token = readLine() else { exit(2) }
        do {
            let gateway = try Gateway(origin: CommandLine.arguments[1], token: token)
            let tree = try Snapshot(gateway: gateway, ref: "main",
                                    safePreviews: CommandLine.arguments.last == "--safe-previews")
            let server = try Loopback(tree)
            server.start()
            FileHandle.standardOutput.write(Data("\(server.host) \(server.password)\n".utf8))
            _ = readLine()
        } catch {
            exit(1)
        }
    }

    #if ASTRA_FINDER_TEST
    static func checkSlots() throws {
        let folder = try Sidebar()
        let previous = try folder.reserve()
        defer { folder.release(previous) }
        let current = try folder.reserve()
        defer { folder.release(current) }
        guard previous.url != current.url else { throw FinderError.sidebar }

        // Replace the first reservation with an unrelated empty folder. A
        // stale cleanup must leave both that folder and the other slot alone.
        let saved = folder.url.appendingPathComponent("saved", isDirectory: true)
        guard rename(previous.url.path, saved.path) == 0 else { throw FinderError.sidebar }
        defer { rmdir(saved.path) }
        guard mkdir(previous.url.path, 0o700) == 0 else { throw FinderError.sidebar }
        defer { rmdir(previous.url.path) }
        folder.release(previous)
        var info = stat()
        guard lstat(previous.url.path, &info) == 0, info.st_ino != previous.inode,
              lstat(current.url.path, &info) == 0, info.st_ino == current.inode else {
            throw FinderError.sidebar
        }
    }
    #endif
}
