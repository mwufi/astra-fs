import Darwin
import Foundation

// Test-only protocol. Share the ephemeral WebDAV credential over a private pipe.
@main
struct TestBridge {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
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
}
