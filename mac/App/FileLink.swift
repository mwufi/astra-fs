import Foundation

extension RemoteFile {
    var isFinderLink: Bool { isFile && (isVideo || (size ?? 0) > 8 << 20) }
}

enum FileLink {
    // The private mount is generated from the same pinned tree. Resolve its
    // virtual names directly. Never open external JSON or trust an embedded URL.
    static func resolve(_ document: URL, volume: URL, entries: [RemoteFile]) -> RemoteFile? {
        func path(_ url: URL) -> String {
            let name = url.standardizedFileURL.path
            if name.hasPrefix("/var/") { return "/private" + name }
            return name
        }
        let root = path(volume) + "/"
        let name = path(document)
        let suffix = ".astrafile"
        guard document.isFileURL, (document.host ?? "").isEmpty,
              document.query == nil, document.fragment == nil, name.hasPrefix(root), name.hasSuffix(suffix)
        else { return nil }
        let original = String(name.dropFirst(root.count).dropLast(suffix.count))
        guard validPath(original) else { return nil }
        return entries.first { $0.isFinderLink && $0.path == original }
    }
}
