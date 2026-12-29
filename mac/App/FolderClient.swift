import Foundation

struct FolderProgress: Decodable, Sendable {
    let phase: String
    let files: Int
    let bytes: Int64

    var title: String {
        switch phase {
        case "scan": return "Scanning"
        case "upload": return "Copying"
        case "verify": return "Reading back"
        case "restore": return "Restoring"
        default: return "Working"
        }
    }
}

struct FolderReceipt: Decodable, Sendable {
    let action: String
    let path: String
    let manifest: String
    let base: String?
    let commit: String?
    let files: Int
    let directories: Int
    let links: Int
    let bytes: Int64

    func matches(_ other: Self) -> Bool {
        path.utf8.elementsEqual(other.path.utf8) && manifest == other.manifest && files == other.files
            && directories == other.directories && links == other.links && bytes == other.bytes
    }
}

enum FolderRequest: Sendable {
    case plan(source: URL, branch: String)
    case copy(source: URL, branch: String, plan: FolderReceipt)
    case verify(source: URL, revision: String)
    case restore(destination: URL, revision: String)

    func fields(_ path: String) throws -> [String: String] {
        let invalid = AstraError("Choose a valid revision and a new folder name.")
        guard validPath(path) else { throw invalid }
        var params = ["path": path]
        switch self {
        case .plan(let source, let branch):
            guard source.isFileURL, validBranch(branch) else { throw invalid }
            params["action"] = "plan"
            params["source"] = source.path
            params["branch"] = branch
        case .copy(let source, let branch, let plan):
            guard source.isFileURL, validBranch(branch), plan.action == "plan",
                  let base = plan.base, validID(base), validID(plan.manifest),
                  plan.path.utf8.elementsEqual(path.utf8) else { throw invalid }
            params["action"] = "import"
            params["source"] = source.path
            params["branch"] = branch
            params["base"] = base
            params["manifest"] = plan.manifest
        case .verify(let source, let revision):
            guard source.isFileURL, validID(revision) else { throw invalid }
            params["action"] = "verify"
            params["source"] = source.path
            params["revision"] = revision
        case .restore(let destination, let revision):
            guard destination.isFileURL, validID(revision) else { throw invalid }
            params["action"] = "restore"
            params["destination"] = destination.path
            params["revision"] = revision
        }
        return params
    }
}

// Every verification runs in a new process, without the gateway's warm data cache.
struct FolderClient: Sendable {
    let python: URL
    let workspace: URL
    let home: URL
    let profile: R2Location?
    let secret: R2Secret?

    private struct Message: Decodable {
        let progress: FolderProgress?
        let result: FolderReceipt?
        let error: String?
    }

    func run(_ request: FolderRequest, path: String,
             progress: @escaping @Sendable (FolderProgress) -> Void = { _ in }) async throws -> FolderReceipt {
        try await Task.detached(priority: .userInitiated) {
            let fields = try request.fields(path)
            let process = Process(), input = Pipe(), output = Pipe()
            process.executableURL = python
            process.environment = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8",
                                   "TMPDIR": NSTemporaryDirectory()]
            process.standardInput = input
            process.standardOutput = output
            process.standardError = FileHandle.nullDevice
            var config = Data()
            if let profile {
                guard let secret else { throw AstraError("Reconnect to your R2 workspace.") }
                config = try secret.request(profile)
                process.arguments = ["-ISB", workspace.appendingPathComponent("r2.py").path, "--home", home.path, "--folder"]
            } else {
                process.arguments = [
                    "-ISB", workspace.appendingPathComponent("scripts/astra_folder.py").path,
                    "--store", home.appendingPathComponent("objects").path, "--json",
                    "--private-root", home.path, "--private-root", workspace.path,
                    "--private-root", Companion.home.deletingLastPathComponent().path,
                    "--private-root", NSHomeDirectory() + "/.astra-fs"
                ]
            }
            config.append(try JSONEncoder().encode(fields))
            config.append(10)
            try process.run()
            let writer = input.fileHandleForWriting
            let reader = output.fileHandleForReading
            defer { try? writer.close(); try? reader.close() }
            try writer.write(contentsOf: config)
            try writer.close()
            var result: FolderReceipt?
            var line = Data()
            let incomplete = AstraError("The folder operation could not be confirmed. Keep your local copy and refresh the branch.")
            while true {
                let block = reader.availableData
                if block.isEmpty { break }
                for byte in block {
                    if byte != 10 {
                        guard line.count < 65536 else { throw incomplete }
                        line.append(byte)
                        continue
                    }
                    guard result == nil, let message = try? JSONDecoder().decode(Message.self, from: line) else {
                        throw incomplete
                    }
                    line.removeAll(keepingCapacity: true)
                    if let error = message.error { throw AstraError(error) }
                    if let value = message.progress { progress(value) }
                    if let receipt = message.result { result = receipt }
                }
            }
            process.waitUntilExit()
            guard process.terminationReason == .exit, process.terminationStatus == 0, line.isEmpty,
                  let receipt = result, receipt.action == fields["action"], receipt.path.utf8.elementsEqual(path.utf8),
                  validID(receipt.manifest), receipt.files >= 0, receipt.bytes >= 0, receipt.directories >= 1,
                  receipt.links >= 0, (receipt.action == "plan" ? validID(receipt.base ?? "") : validID(receipt.commit ?? "")),
                  fields["revision"] == nil || fields["revision"] == receipt.commit else { throw incomplete }
            if case .copy(_, _, let plan) = request, !plan.matches(receipt) {
                throw AstraError("The copy receipt differs from the reviewed folder. Keep your original and check the branch.")
            }
            return receipt
        }.value
    }
}
