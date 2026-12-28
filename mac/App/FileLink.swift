#if ASTRA_FINDER_TEST
import Foundation

extension RemoteFile {
    var isFinderLink: Bool { isFile && (isVideo || (size ?? 0) > 8 << 20) }
}

enum FileLink {
    // The private mount is generated from the same pinned tree. Resolve its
    // virtual names directly. Never open external JSON or trust an embedded URL.
    static func resolve(_ document: URL, volume: URL, entries: [RemoteFile]) -> RemoteFile? {
        guard document.isFileURL, document.baseURL == nil, (document.host ?? "").isEmpty,
              document.user == nil, document.password == nil, document.port == nil,
              document.query == nil, document.fragment == nil, !document.hasDirectoryPath,
              document.path(percentEncoded: true).split(separator: "/").allSatisfy({ part in
                  guard let value = String(part).removingPercentEncoding else { return false }
                  return value != "." && value != ".." && !value.contains("/") && !value.contains("\0")
              }) else { return nil }
        func path(_ url: URL) -> String {
            let name = url.path
            if name.hasPrefix("/var/") { return "/private" + name }
            return name
        }
        let root = path(volume) + "/"
        let name = path(document)
        let suffix = ".astrafile"
        guard name.hasPrefix(root), name.hasSuffix(suffix) else { return nil }
        let original = String(name.dropFirst(root.count).dropLast(suffix.count))
        guard validPath(original) else { return nil }
        return entries.first { $0.isFinderLink && $0.path == original }
    }
}
#endif
