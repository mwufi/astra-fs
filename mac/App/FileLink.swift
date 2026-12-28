import Foundation

struct FileLink: Decodable {
    let v: Int
    let commit: String
    let path: String

    static func from(_ document: URL, in volume: URL) async throws -> FileLink {
        try await Task.detached {
            let invalid = AstraError("Open a file link from the active Astra Finder volume.")
            guard document.isFileURL, document.pathExtension.lowercased() == "astrafile",
                  document.standardizedFileURL.path.hasPrefix(volume.standardizedFileURL.path + "/")
            else { throw invalid }
            let fd = Darwin.open(document.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
            guard fd >= 0 else { throw invalid }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? handle.close() }
            var info = stat()
            guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, (1...65536).contains(info.st_size),
                  let bytes = try handle.read(upToCount: 65537), bytes.count == info.st_size,
                  let link = try? JSONDecoder().decode(FileLink.self, from: bytes),
                  link.v == 1, validID(link.commit), validPath(link.path) else { throw invalid }
            return link
        }.value
    }
}
