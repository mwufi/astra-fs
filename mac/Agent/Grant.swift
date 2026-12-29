import Darwin
import Foundation

@main
struct AgentGrant {
    static let usage = """
    Usage
      astra-grant --list
      astra-grant PROFILE_ID [--seconds 60..3600] [--write] | ssh HOST 'cd astra-fs && python3 -IB scripts/astra_r2.py -- head main'

    The session covers every object in the saved workspace prefix. A write grant
    can replace objects, including branch heads. Give it only to a trusted host.
    """

    static func main() {
        do { try run(Array(CommandLine.arguments.dropFirst())) }
        catch {
            let reason = (error as? R2Failure)?.errorDescription ?? "Could not issue the R2 session."
            FileHandle.standardError.write(Data((reason + "\n").utf8))
            exit(1)
        }
    }

    static func run(_ args: [String]) throws {
        if args == ["--help"] {
            print(usage)
            return
        }
        guard let defaults = UserDefaults(suiteName: "dev.astrafs.desktop") else {
            throw R2Failure("Could not open saved Astra FS settings.")
        }
        let profiles = SavedR2(defaults: defaults).all
        if args == ["--list"] {
            for profile in profiles { print("\(profile.id)\t\(profile.display)") }
            return
        }
        guard let id = args.first, let location = profiles.first(where: { $0.id == id }) else {
            throw R2Failure("Choose one saved profile ID with astra-grant --list.")
        }
        var rest = args.dropFirst()
        var write = false, seconds: Int?
        while let option = rest.popFirst() {
            switch option {
            case "--write" where !write: write = true
            case "--seconds" where seconds == nil:
                guard let value = rest.popFirst(), let count = Int(value), (60...3600).contains(count) else {
                    throw R2Failure(usage)
                }
                seconds = count
            default: throw R2Failure(usage)
            }
        }
        var out = stat()
        guard fstat(STDOUT_FILENO, &out) == 0, out.st_mode & S_IFMT == S_IFIFO else {
            throw R2Failure("Pipe the short-lived session directly into the trusted agent over SSH.")
        }
        let grant = try R2Grant.issue(R2Keychain.load(location), for: location,
                                      writable: write, seconds: seconds ?? 900)
        try FileHandle.standardOutput.write(contentsOf: grant.request(location))
    }
}
