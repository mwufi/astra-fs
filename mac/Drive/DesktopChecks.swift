// A headless app entry point for the isolated drive and gateway fixture.
import Foundation
import UniformTypeIdentifiers

@main
struct DriveChecks {
    @MainActor
    static func waitFor(_ workspace: Workspace, _ message: String,
                        until check: () -> Bool) async throws {
        let end = ContinuousClock.now + .seconds(25)
        while !check() && ContinuousClock.now < end {
            if let error = workspace.error { throw AstraError(error) }
            try await Task.sleep(for: .milliseconds(100))
        }
        guard check() else { throw AstraError(message) }
    }

    @MainActor
    static func run(_ workspace: Workspace) async throws {
        guard CommandLine.arguments.count == 2,
              CommandLine.arguments[1].range(of: #"^http://127\.0\.0\.1:[0-9]+\z"#, options: .regularExpression) != nil else {
            throw AstraError("Run the private test_drive.py fixture.")
        }
        workspace.address = CommandLine.arguments[1]
        workspace.token = try Credentials.read(URL(fileURLWithPath: "tokens/agent.token"))
        await workspace.connect()
        guard workspace.connected, let before = workspace.tree?.commit else {
            throw AstraError("Test connection failed.")
        }
        // A Favorite created offline should keep resolving to ordinary files
        // while its child is mounted and after a full reconnect.
        let favorite = try await Companion(local: false).prepareSidebar()
        let creation: [URL.BookmarkCreationOptions] = [
            [], [.minimalBookmark], [.suitableForBookmarkFile], [.withoutImplicitSecurityScope]
        ]
        let resolution: [URL.BookmarkResolutionOptions] = [[.withoutUI, .withoutMounting], [.withoutUI]]
        let bookmarks = try creation.map { try favorite.bookmarkData(options: $0) }
        let reconnect = "Connect to Astra FS.astradrive"
        let legacy = favorite.appendingPathComponent(reconnect)
        guard Companion.isDriveShortcut(legacy),
              try await Companion(local: false).prepareSidebar(native: true) == favorite,
              !FileManager.default.fileExists(atPath: legacy.path) else {
            throw AstraError("Could not migrate an existing Finder Favorite.")
        }

        func resolveFavorite() throws -> URL {
            for bookmark in bookmarks {
                for options in resolution {
                    var stale = false
                    let url = try URL(resolvingBookmarkData: bookmark, options: options,
                                      relativeTo: nil, bookmarkDataIsStale: &stale)
                    guard !stale, url.isFileURL, url.path == favorite.path else {
                        throw AstraError("The Finder bookmark went stale or moved.")
                    }
                }
            }
            let visible = try FileManager.default.contentsOfDirectory(
                at: favorite, includingPropertiesForKeys: [.isDirectoryKey], options: [.skipsHiddenFiles]
            )
            guard visible.map({ $0.lastPathComponent }) == ["Files"],
                  try visible[0].resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true else {
                throw AstraError("The Favorite should have exactly one visible Files folder.")
            }
            return visible[0]
        }
        guard try Companion.isDriveShortcut(resolveFavorite().appendingPathComponent(reconnect)) else {
            throw AstraError("The offline Favorite did not expose the reconnect action.")
        }
        let point = try await workspace.attachDrive()
        guard workspace.drive?.writable == true, workspace.drive?.ref == "main" else {
            throw AstraError("Missing live branch.")
        }
        let initial = try JSONSerialization.data(withJSONObject: ["point": point.path])
        try FileHandle.standardOutput.write(contentsOf: initial + Data([10]))
        try await waitFor(workspace, "Items beside the disk should raise a local-only warning.") {
            workspace.drive?.favorite == "outside" && workspace.drive?.favoriteWarning != nil &&
                workspace.driveSummary != "Synced" && workspace.drive?.commit == before
        }
        try FileHandle.standardOutput.write(contentsOf: Data("outside\n".utf8))
        try await waitFor(workspace, "The warning should clear after moving the local item away.") {
            workspace.drive?.favorite == "clear" && workspace.drive?.favoriteWarning == nil &&
                workspace.driveSummary == "Synced" && workspace.drive?.commit == before
        }
        try FileHandle.standardOutput.write(contentsOf: Data("clear\n".utf8))
        try await waitFor(workspace, "Desktop did not receive a Finder save.") {
            workspace.entries.contains { $0.path == "Scenes/story.txt" } &&
            workspace.drive?.commit == workspace.tree?.commit &&
            workspace.drive?.pending == 0
        }
        try await waitFor(workspace, "Desktop did not follow a remote rename.") {
            workspace.entries.contains { $0.path == "Scenes/final.txt" } &&
            !workspace.entries.contains { $0.path == "Scenes/story.txt" }
        }
        try FileHandle.standardOutput.write(contentsOf: Data("updated\n".utf8))
        guard await Task.detached(operation: { readLine() }).value == "history" else {
            throw AstraError("Expected history command")
        }
        // Simulate an editor keeping a live file open across a quit request.
        // A busy volume must keep serving its client, then detach after close.
        let item = try resolveFavorite().appendingPathComponent("Scenes/final.txt")
        guard let document = workspace.entries.first(where: { $0.path == "Scenes/final.txt" }),
              workspace.mountedItem(document)?.path == item.path else {
            throw AstraError("Show in Finder resolved the wrong document.")
        }
        let info = try item.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey,
                                                     .nameKey, .contentTypeKey, .fileSizeKey])
        guard info.name == "final.txt", info.isRegularFile == true, info.isSymbolicLink == false,
              info.contentType?.conforms(to: .plainText) == true, info.fileSize == 10 else {
            throw AstraError("Expected an ordinary ten-byte text document under the Favorite.")
        }
        let editor = try FileHandle(forReadingFrom: item)
        guard !(await workspace.unmount()), workspace.drive?.busy == true,
              workspace.drive?.disconnecting == true, workspace.mounted == point,
              workspace.error?.contains("Close files") == true,
              try editor.readToEnd() == Data("from agent".utf8) else {
            try? editor.close()
            throw AstraError("Busy eject lost an open file or misreported its state.")
        }
        workspace.error = nil
        try editor.close()
        try await waitFor(workspace, "Closing the file did not finish the pending eject.") {
            workspace.mounted == nil && workspace.drive == nil
        }
        guard try Companion.isDriveShortcut(resolveFavorite().appendingPathComponent(reconnect)),
              try await workspace.attachDrive() == point,
              try Data(contentsOf: resolveFavorite().appendingPathComponent("Scenes/final.txt")) ==
                Data("from agent".utf8) else {
            throw AstraError("Eject changed the Finder Favorite location.")
        }
        await workspace.changeBranch(commit: before)
        guard workspace.isPast, workspace.drive?.commit == before, workspace.drive?.writable == false,
              workspace.mounted == point, workspace.error == nil else {
            throw AstraError(workspace.error ?? "Past revision was not read only.")
        }
        try FileHandle.standardOutput.write(contentsOf: Data("history\n".utf8))
        guard await Task.detached(operation: { readLine() }).value == "live" else {
            throw AstraError("Expected live command")
        }
        await workspace.changeBranch("main")
        guard !workspace.isPast, workspace.drive?.writable == true, workspace.mounted == point else {
            throw AstraError(workspace.error ?? "Did not reconnect the live branch.")
        }
        try FileHandle.standardOutput.write(contentsOf: Data("live\n".utf8))
        try await waitFor(workspace, "External eject was not detected.") { workspace.mounted == nil }
        guard await workspace.disconnect() else { throw AstraError("Could not close the workspace") }
    }

    @MainActor
    static func main() async {
        let workspace = Workspace()
        do { try await run(workspace) }
        catch {
            _ = await workspace.disconnect()
            FileHandle.standardError.write(Data("Drive check failed. \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
