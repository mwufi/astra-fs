import Darwin
import Foundation
import NetFS

@main
struct FinderHelper {
    static func main() async {
        signal(SIGPIPE, SIG_IGN)
        let parent = getppid()
        do {
            let args = CommandLine.arguments
            if args.count == 2, args[1] == "--prepare-drive" {
                let favorite = try Sidebar.prepareDrive { try mountFlags($0) != nil }
                try report(["path": favorite.path])
                return
            }
            if args.count == 2, args[1] == "--prepare-sidebar" {
                let sidebar = try Sidebar()
                try sidebar.prepare { try mountFlags($0) != nil }
                try report(["path": sidebar.url.path])
                return
            }
            guard (2...4).contains(args.count), args.count < 4 || args[3] == "--safe-previews",
                  isatty(STDIN_FILENO) == 0,
                  let token = readLine() else { throw FinderError.configuration }
            let ref = args.count >= 3 ? args[2] : "main"
            let safePreviews = args.count == 4
            guard !ref.isEmpty, !ref.hasPrefix("-"), ref.utf8.count <= 255,
                  ref.utf8.allSatisfy({ (33...126).contains($0) }) else { throw FinderError.configuration }
            let gateway = try Gateway(origin: args[1], token: token)
            let snapshot = try Snapshot(gateway: gateway, ref: ref, safePreviews: safePreviews)
            guard getppid() == parent else { return }
            if !safePreviews {
                let warning = "Direct mode lets Finder download entire files for previews, including nearby files. "
                    + "Use REF --safe-previews to protect movies and files larger than 8 MiB.\n"
                FileHandle.standardError.write(Data(warning.utf8))
            }
            try await run(snapshot, parent: parent, visible: safePreviews)
        } catch {
            // Keep Foundation diagnostics and credentials out of the terminal.
            let message: String
            switch error {
            case FinderError.configuration:
                message = "Run astra-finder GATEWAY_ORIGIN [REF [--safe-previews]] with one bearer token line piped on stdin"
            case FinderError.mount(let code): message = "NetFS mount failed (\(code))"
            case FinderError.sidebar: message = "Astra FS could not prepare its private Finder folder."
            case FinderError.unmount(let code): message = "Unmount failed (\(code)). Eject the Astra volume in Finder."
            case FinderError.socket: message = "Could not open the loopback listener"
            case FinderError.invalidTree: message = "The gateway returned an invalid or unsupported tree"
            case FinderError.previewName:
                message = "A name conflicts with the reserved .astrafile suffix or exceeds the preview length limit. No volume was mounted."
            default: message = "Could not load the snapshot. Check the gateway, ref and read access."
            }
            FileHandle.standardError.write(Data((message + "\n").utf8))
            exit(1)
        }
    }

    static func report(_ values: [String: String]) throws {
        let ready = try JSONSerialization.data(withJSONObject: values, options: [.withoutEscapingSlashes])
        try FileHandle.standardOutput.write(contentsOf: ready + Data([10]))
    }

    static func run(_ snapshot: Snapshot, parent: pid_t, visible: Bool) async throws {
        let stop = DispatchSemaphore(value: 0)
        let signals = [SIGINT, SIGTERM, SIGHUP, SIGQUIT].map { number in
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .global())
            source.setEventHandler { stop.signal() }
            source.resume()
            return source
        }
        defer { signals.forEach { $0.cancel() } }

        let sidebar = try Sidebar()
        if visible { try sidebar.prepare { try mountFlags($0) != nil } }
        let slot = try sidebar.reserve()
        defer { sidebar.release(slot) }
        let point = slot.url
        let path = point.path

        let server = try Loopback(snapshot)
        let source = "http://\(server.host)\(WebDAV.root)"
        server.start()
        let options: NSMutableDictionary = [
            "UIOption": "NoUI", "AllowLoopback": true, "ForceNewSession": true, "NoUserPreferences": true
        ]
        // Auto-browsing an unrestricted direct mount can fetch entire movies.
        let flags = MNT_RDONLY | MNT_NOEXEC | MNT_NOSUID | MNT_NODEV | MNT_QUARANTINE
            | (visible ? 0 : MNT_DONTBROWSE)
        let mountOptions: NSMutableDictionary = ["MountFlags": flags, "MountAtMountDir": true]
        let status = NetFSMountURLSync(URL(string: source)! as CFURL, point as CFURL,
                                       "astra" as CFString, server.password as CFString, options, mountOptions, nil)
        guard status == 0 else { throw FinderError.mount(status) }
        guard let mounted = try mountFlags(path, source: source) else { throw FinderError.mount(ENOENT) }
        let protections = UInt32(MNT_RDONLY | MNT_NOEXEC | MNT_NOSUID | MNT_NODEV)
        guard mounted & protections == protections, !visible || mounted & UInt32(MNT_DONTBROWSE) == 0 else {
            try await eject(point, source)
            throw FinderError.mount(EPERM)
        }

        do {
            try report(["commit": snapshot.commit, "path": path])
        } catch {
            try await eject(point, source)
            throw FinderError.mount(EPIPE)
        }
        try waitForExit(stop, parent, path, source)
        try await eject(point, source)
    }

    static func waitForExit(_ stop: DispatchSemaphore, _ parent: pid_t, _ path: String, _ source: String) throws {
        while stop.wait(timeout: .now() + 1) == .timedOut && getppid() == parent {
            if try mountFlags(path, source: source) == nil { break }
        }
    }

    static func eject(_ point: URL, _ source: String) async throws {
        guard try mountFlags(point.path, source: source) != nil else { return }
        do {
            try await FileManager.default.unmountVolume(at: point, options: .withoutUI)
        } catch {
            throw FinderError.unmount(Int32(clamping: (error as NSError).code))
        }
    }

    static func mountFlags(_ path: String, source: String? = nil) throws -> UInt32? {
        var list: UnsafeMutablePointer<statfs>?
        let count = getmntinfo_r_np(&list, MNT_NOWAIT)
        guard count > 0, let list else { throw FinderError.unmount(errno) }
        defer { free(list) }
        for item in UnsafeBufferPointer(start: list, count: Int(count)) {
            let matches = withUnsafeBytes(of: item.f_mntonname) {
                $0.prefix(while: { $0 != 0 }).elementsEqual(path.utf8)
            }
            if matches {
                let address = withUnsafeBytes(of: item.f_mntfromname) {
                    String(decoding: $0.prefix(while: { $0 != 0 }), as: UTF8.self)
                }
                if let source { return address == source ? item.f_flags : nil }
                let kind = withUnsafeBytes(of: item.f_fstypename) {
                    String(decoding: $0.prefix(while: { $0 != 0 }), as: UTF8.self)
                }
                let prefix = "http://127.0.0.1:"
                guard kind == "webdav", item.f_owner == geteuid(),
                      address.hasPrefix(prefix), address.hasSuffix(WebDAV.root),
                      UInt16(address.dropFirst(prefix.count).dropLast(WebDAV.root.count)) != nil,
                      item.f_flags & UInt32(MNT_RDONLY) != 0 else { throw FinderError.sidebar }
                return item.f_flags
            }
        }
        return nil
    }
}
