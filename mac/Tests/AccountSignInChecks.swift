// Synthetic responses only. This test target has no service origin, secrets,
// real browser, workspace, credential store, or request on the network.
import AppKit
import SwiftUI

private let service = AstraService("https://demo.example.workers.dev")!
private let token = String(repeating: "a", count: 64)
private let invite = String(repeating: "b", count: 64)
private let identity = String(repeating: "c", count: 32)
private let register = #"{"state":"register","code":"012345","interval":3,"expires":1400}"#
private let login = #"{"state":"login","code":"902103","interval":3,"expires":1400}"#
private let session = #"{"account":"\#(identity)","expires":4000}"#
private let approved = #"{"account":"\#(identity)","expires":4000,"token":"\#(token)"}"#
private let ok = #"{"ok":true}"#

private actor MemoryVault: AccountVault {
    private(set) var saved: String?
    private(set) var reads = 0
    var failSave = false

    init(_ initial: String? = nil, failSave: Bool = false) {
        saved = initial
        self.failSave = failSave
    }

    func load(_ origin: AstraService) -> String? {
        precondition(origin == service)
        reads += 1
        return saved
    }
    func save(_ value: String, for origin: AstraService) throws {
        precondition(origin == service && value == token)
        if failSave { throw AccountIssue.keychain }
        saved = value
    }
    func remove(_ origin: AstraService) {
        precondition(origin == service)
        saved = nil
    }
}

private actor Script {
    private var replies: [(String, Int, String)]
    private var deviceID = ""
    private var invited: Bool
    private var hold: String?
    private var paused: CheckedContinuation<Void, Never>?
    private(set) var cancelled = false

    init(_ replies: [(String, Int, String)], invited: Bool = false, hold: String? = nil) {
        self.replies = replies
        self.invited = invited
        self.hold = hold
    }

    func done() { precondition(replies.isEmpty && paused == nil) }

    func waitForPause(afterCancellation: Bool = false) async throws {
        for _ in 0..<500 {
            if paused != nil && (!afterCancellation || cancelled) { return }
            try await Task.sleep(for: .milliseconds(5))
        }
        preconditionFailure("Expected pending request was never observed")
    }

    func release() {
        paused!.resume()
        paused = nil
    }

    func run(_ request: URLRequest) async throws -> (Int, Data) {
        precondition(!replies.isEmpty)
        let (route, status, json) = replies.removeFirst()
        precondition(request.url?.absoluteString == service.origin + "/v1/" + route)
        precondition(request.httpMethod == "POST" && !request.httpShouldHandleCookies)
        precondition(request.value(forHTTPHeaderField: "Content-Type") == "application/json")
        let authorization = request.value(forHTTPHeaderField: "Authorization")
        let fields = try JSONDecoder().decode([String: String].self, from: request.httpBody!)
        switch route {
        case "device":
            deviceID = fields["id"] ?? ""
            precondition(validID(deviceID) && authorization == nil)
            precondition(fields == (invited ? ["id": deviceID, "invite": invite] : ["id": deviceID]))
            invited = false
        case "poll", "device/cancel":
            precondition(fields.count == 1 && authorization == nil)
            let verifier = fields["verifier"] ?? ""
            precondition(validID(verifier) && AstraService.digest(verifier) == deviceID)
            if route == "device/cancel" { cancelled = true }
        case "logout", "session":
            precondition(fields.isEmpty && authorization == "Bearer " + token)
        default: preconditionFailure()
        }
        if route == hold {
            hold = nil
            await withCheckedContinuation { paused = $0 }
            try Task.checkCancellation()
        }
        if status == 0 { throw URLError(.notConnectedToInternet) }
        return (status, Data(json.utf8))
    }
}

@MainActor
enum AccountSignInChecks {
    // Capture the actual SwiftUI action from the header's only button. This
    // stays inside the test process and needs no system Accessibility access.
    private struct HeaderButton: PrimitiveButtonStyle {
        final class Action { var press: (() -> Void)? }
        let action = Action()
        func makeBody(configuration: Configuration) -> some View {
            action.press = { configuration.trigger() }
            return configuration.label.frame(minHeight: 1)
        }
    }

    private static func check(_ value: Bool, line: Int = #line) {
        precondition(value, "Account check failed at line \(line)")
    }

    private static func invalid(_ body: () throws -> Void) {
        do { try body(); preconditionFailure("Unsafe invitation accepted") }
        catch { check((error as? AccountIssue) == .unsafeInvite) }
    }

    // Dispatch only to the invisible test panel, never through the system event queue.
    private static func key<V: View>(_ character: String, code: UInt16, in panel: V) async throws {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 450, height: 500),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        window.contentView = NSHostingView(rootView: panel)
        window.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(100))
        let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                                   timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                                   context: nil, characters: character, charactersIgnoringModifiers: character,
                                   isARepeat: false, keyCode: code)!
        check(!window.isVisible && window.performKeyEquivalent(with: key))
    }

    private static func escape(_ account: AccountSignIn) async throws {
        try await key("\u{1b}", code: 53, in: AccountPanel(account: account).frame(width: 384, height: 500))
        for _ in 0..<100 where account.stage != .cancelling { try await Task.sleep(for: .milliseconds(5)) }
        check(account.stage == .cancelling)
    }

    private static func invitationChecks(_ directory: URL, _ file: URL) throws {
        let store = AccountInvitation.Store(service: service, directory: directory)
        check(try store.load() == nil)
        try Data(invite.utf8).write(to: file)
        check(chmod(file.path, 0o644) == 0)
        invalid { _ = try store.load() }
        check(chmod(file.path, 0o400) == 0)
        check(try store.load()?.code == invite)
        let alias = directory.appendingPathComponent("other")
        check(link(file.path, alias.path) == 0)
        invalid { _ = try store.load() }
        check(unlink(alias.path) == 0)
        check(rename(file.path, alias.path) == 0)
        check(symlink(alias.path, file.path) == 0)
        invalid { _ = try store.load() }
        check(unlink(file.path) == 0)
        check(mkfifo(file.path, 0o600) == 0)
        invalid { _ = try store.load() }
        check(unlink(file.path) == 0)
        for malformed in [invite.uppercased(), invite + "0", invite + "\n\n", " " + invite] {
            try Data(malformed.utf8).write(to: file)
            invalid { _ = try store.load() }
        }
        try Data((invite + "\n").utf8).write(to: file)
        let before = try store.load()!
        try Data((invite + "\n").utf8).write(to: file, options: .atomic)
        do { try store.consume(before); preconditionFailure("Replacement invitation deleted") }
        catch { check((error as? AccountIssue) == .staleInvite) }
        check(try store.load()?.code == invite)
        let linked = directory.appendingPathComponent("linked", isDirectory: true)
        check(symlink(directory.path, linked.path) == 0)
        invalid { _ = try AccountInvitation.Store(service: service, directory: linked).load() }
        check(unlink(linked.path) == 0)
    }

    private static func temporaryDirectory() -> URL {
        // Foundation can rewrite /private/tmp or /private/var through symbolic
        // links. The invitation reader deliberately rejects those aliases.
        let physical = realpath(ProcessInfo.processInfo.environment["TMPDIR"]!, nil)!
        defer { free(physical) }
        let base = URL(fileURLWithPath: String(cString: physical), isDirectory: true)
        let directory = base.appendingPathComponent(UUID().uuidString, isDirectory: true)
        check(mkdir(directory.path, 0o700) == 0)
        return directory
    }

    static func connectedDrive(_ model: Workspace) async throws {
        let args = Array(CommandLine.arguments.dropFirst())
        guard let profile = model.r2, let mount = model.mounted, let origin = model.api?.origin else {
            preconditionFailure("Expected a mounted synthetic workspace")
        }
        check(args == ["--open-r2", profile.id, "--mount"])
        let commit = model.tree?.commit
        let branch = model.branch
        let vault = MemoryVault(token)
        let script = Script([("session", 200, session), ("logout", 200, ok),
                             ("device", 200, login), ("poll", 200, approved), ("logout", 200, ok)], hold: "poll")
        let api = AccountAPI(service: service, send: { try await script.run($0) }, now: { 1000 }, wait: { _ in })
        let directory = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        var opened = 0
        let account = AccountSignIn(api: api, vault: vault, invitationDirectory: directory) { url in
            check(url.path == "/sign-in" && validID(url.fragment ?? ""))
            opened += 1
            return true
        }
        var showingAccount = false
        func pressHeader() {
            let button = HeaderButton()
            let state = Binding(get: { showingAccount }, set: { showingAccount = $0 })
            let header = WorkspaceDetailsHeader(account: account, showingAccount: state)
            let host = NSHostingView(rootView: VStack { header }.buttonStyle(button).frame(width: 406))
            _ = host.fittingSize
            check(button.action.press != nil)
            button.action.press?()
            button.action.press = nil
        }
        func stillConnected() {
            check(model.connected && model.mounted == mount && model.r2 == profile)
            check(model.api?.origin.url == origin.url && model.api?.origin.token == origin.token)
            check(model.branch == branch && model.tree?.commit == commit && model.savedR2 == [profile])
            check(model.sheet == .endpoint && model.drive?.pending == 0)
        }
        account.welcome(launchingDrive: args.first == "--open-r2")
        model.sheet = .endpoint
        defer { model.sheet = nil }
        let details = ConnectionInfo(model: model, account: account)
        try DesktopPresentationChecks.render(details, "drive-account-entry")
        check(account.job == nil && account.identity == nil && opened == 0)
        check(await vault.reads == 0)
        pressHeader()
        await account.job?.value
        check(showingAccount && account.identity?.account == identity && opened == 0)
        check(await vault.reads == 1)
        stillConnected()
        try DesktopPresentationChecks.render(details, "drive-account-connected")
        showingAccount = false
        pressHeader()
        await account.job?.value
        check(account.identity == nil && !showingAccount)
        check(await vault.saved == nil)
        stillConnected()

        // Without a saved account, choosing the control only reveals the
        // passkey panel. Return on that panel explicitly starts the browser.
        pressHeader()
        await account.job?.value
        check(showingAccount && account.identity == nil && opened == 0)
        check(await vault.reads == 2)
        let panel = AccountPanel(account: account, workspaceOpen: true).padding(22).frame(width: 450)
        try DesktopPresentationChecks.render(panel, "drive-account-passkey")
        try await key("\r", code: 36, in: panel)
        try await script.waitForPause()
        check(opened == 1 && account.identity == nil)
        try DesktopPresentationChecks.render(panel, "drive-account-compare")
        stillConnected()
        await script.release()
        await account.job?.value
        check(account.identity?.account == identity && account.issue == nil)
        check(await vault.saved == token)
        pressHeader()
        await account.job?.value
        check(account.identity == nil && opened == 1)
        check(await vault.saved == nil)
        stillConnected()
        await script.done()
        print("Connected drive account controls passed without changing workspace or credentials")
    }

    static func run() async throws {
        check(AstraService.configured == nil)
        for address in ["http://demo.example.workers.dev", service.origin + "/", service.origin + "#x",
                        service.origin + "?x", service.origin + ":443", service.origin + ".example.com",
                        "https://foo@demo.example.workers.dev", "https://.example.workers.dev",
                        "https://-bad.example.workers.dev", "https://a.b.c.workers.dev", "https://127.0.0.1"] {
            check(AstraService(address) == nil)
        }
        let settings = AccountHTTP.configuration()
        check(settings.httpCookieStorage == nil && settings.urlCache == nil && settings.urlCredentialStorage == nil)
        check(!settings.httpShouldSetCookies)
        let dummy = URLSession(configuration: settings)
        let request = URLRequest(url: URL(string: service.origin)!)
        let task = dummy.dataTask(with: request) // Never resumed.
        let redirect = HTTPURLResponse(url: request.url!, statusCode: 307, httpVersion: nil, headerFields: nil)!
        AccountHTTP().urlSession(dummy, task: task, willPerformHTTPRedirection: redirect, newRequest: request) {
            precondition($0 == nil)
        }
        dummy.invalidateAndCancel()

        let directory = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let file = directory.appendingPathComponent(AstraService.digest(service.origin) + ".invite")
        try invitationChecks(directory, file)
        let model = Workspace()
        func render(_ account: AccountSignIn, _ name: String) throws {
            let welcome = Welcome(model: model, account: account).frame(width: 940, height: 610)
            try DesktopPresentationChecks.render(welcome, "account-" + name)
        }

        var browserOpened = false
        func controller(_ wire: Script, _ vault: MemoryVault, pause: Bool = false,
                        browser: Bool = true) -> AccountSignIn {
            let api = AccountAPI(service: service, send: { try await wire.run($0) }, now: { 1000 },
                                 wait: { interval in
                                     precondition(interval == 3)
                                     if pause { try await Task.sleep(for: .seconds(30)) }
                                 })
            return AccountSignIn(api: api, vault: vault, invitationDirectory: directory) { url in
                check(url.absoluteString == service.origin + "/sign-in#" + (url.fragment ?? ""))
                check(validID(url.fragment ?? "") && url.fragment != invite)
                browserOpened = true
                return browser
            }
        }

        let memory = MemoryVault()
        let wire = Script([("device", 200, register), ("poll", 202, #"{"pending":true}"#),
                           ("poll", 200, approved), ("session", 200, session), ("logout", 200, #"{"ok":true}"#)],
                          invited: true)
        let user = controller(wire, memory)
        user.welcome(launchingDrive: true)
        check(user.job == nil)
        check(await memory.reads == 0)
        user.resume()
        await user.job?.value
        check(await memory.reads == 1)
        try render(user, "welcome")
        await user.job?.value
        user.start()
        await user.job?.value
        check(browserOpened && user.identity?.account == identity && user.issue == nil)
        check(await memory.saved == token)
        check(!FileManager.default.fileExists(atPath: file.path))
        check(!model.connected && model.r2 == nil)
        try render(user, "connected")
        let resumed = controller(wire, memory)
        resumed.welcome(launchingDrive: false)
        await resumed.job?.value
        check(resumed.identity == user.identity)
        resumed.signOut()
        await resumed.job?.value
        check(resumed.identity == nil && resumed.issue == nil)
        check(await memory.saved == nil)
        await wire.done()

        try Data(invite.utf8).write(to: file)
        let retry = Script([("device", 403, "{}"), ("device", 200, login), ("poll", 200, approved)], invited: true)
        let fallback = controller(retry, memory)
        fallback.start()
        await fallback.job?.value
        check(fallback.canSkipInvite)
        try render(fallback, "invite")
        fallback.start(skipInvite: true)
        await fallback.job?.value
        check(fallback.identity != nil && FileManager.default.fileExists(atPath: file.path))
        await retry.done()

        let initial = ("device", 200, register)
        let stop = ("device/cancel", 200, ok)
        let waiting = Script([initial, stop], invited: true, hold: "device/cancel")
        let pending = controller(waiting, MemoryVault(), pause: true)
        pending.start()
        for _ in 0..<500 where pending.stage == .starting { try await Task.sleep(for: .milliseconds(5)) }
        check(pending.stage == .comparing(try JSONDecoder().decode(AccountChallenge.self, from: Data(register.utf8))))
        let active = pending.job
        try render(pending, "compare")
        try await escape(pending)
        try await waiting.waitForPause(afterCancellation: true)
        pending.cancel()
        pending.start()
        check(pending.stage == .cancelling)
        try render(pending, "cancelling")
        await waiting.release()
        await active?.value
        check(pending.identity == nil && pending.issue == nil && pending.stage == .idle)
        check(FileManager.default.fileExists(atPath: file.path))
        await waiting.done()

        // Cancel while /device is still being created. Sending the cancellation
        // before this response could leave a new request behind on the server.
        browserOpened = false
        let opening = Script([initial, stop], invited: true, hold: "device")
        let early = controller(opening, MemoryVault())
        early.start()
        try await opening.waitForPause()
        try await escape(early)
        check(await !opening.cancelled)
        await opening.release()
        await early.job?.value
        check(!browserOpened && early.stage == .idle && early.issue == nil)
        await opening.done()

        let cancellationCases: [(Int, String, AccountIssue?)] = [
            (200, ok, nil), (409, "{}", .alreadyApproved), (410, "{}", .expired),
            (0, "", .unconfirmedCancellation), (200, #"{"ok":false}"#, .unconfirmedCancellation),
            (202, #"{"pending":true}"#, .unconfirmedCancellation)
        ]
        for (status, body, expected) in cancellationCases {
            let script = Script([initial, ("poll", 202, #"{"pending":true}"#), ("device/cancel", status, body)],
                                invited: true, hold: "poll")
            let storage = MemoryVault()
            let account = controller(script, storage)
            account.start()
            try await script.waitForPause()
            account.cancel()
            try await script.waitForPause(afterCancellation: true)
            await script.release()
            await account.job?.value
            check(account.stage == .idle && account.issue == expected && account.identity == nil)
            if status == 0 { try render(account, "cancel-offline") }
            if status == 409 { try render(account, "approved-before-cancel") }
            check(await storage.saved == nil)
            check(FileManager.default.fileExists(atPath: file.path))
            await script.done()
        }

        // The server already consumed the verifier and minted a token. Retire
        // it even if cancel reports the request missing, then allow a new login.
        for (status, invited) in [(200, true), (200, false), (401, true), (0, true)] {
            let script = Script([invited ? initial : ("device", 200, login), ("poll", 200, approved), ("device/cancel", 410, "{}"),
                                 ("logout", status, ok), ("device", 200, login), ("poll", 200, approved)],
                                invited: invited, hold: "poll")
            let storage = MemoryVault()
            let account = controller(script, storage)
            account.start(skipInvite: !invited)
            try await script.waitForPause()
            account.cancel()
            try await script.waitForPause(afterCancellation: true)
            account.start(skipInvite: true)
            check(account.stage == .cancelling)
            await script.release()
            await account.job?.value
            check(account.issue == (status == 0 ? .unconfirmedCancellation : .alreadyApproved))
            check(account.canSkipInvite == invited)
            check(account.identity == nil && !account.canRetrySession)
            check(await storage.saved == nil)
            check(FileManager.default.fileExists(atPath: file.path))
            account.start(skipInvite: true)
            await account.job?.value
            check(account.identity?.account == identity && account.issue == nil)
            check(await storage.saved == token)
            await script.done()
        }

        let errors: [([(String, Int, String)], AccountIssue)] = [
            ([("device", 0, "")], .offline), ([("device", 429, "")], .busy),
            ([("device", 200, "{}")], .service), ([("device", 302, "{}")], .service),
            ([("device", 200, register.replacingOccurrences(of: "1400", with: "999"))], .expired),
            ([("device", 200, register.replacingOccurrences(of: "012345", with: "123"))], .service),
            ([("device", 200, register), ("poll", 403, "{}")], .invalidInvite),
            ([("device", 200, register), ("poll", 404, "{}")], .denied),
            ([("device", 200, register), ("poll", 410, "{}")], .expired),
            ([("device", 200, register), ("poll", 202, #"{"pending":false}"#)], .service),
            ([("device", 200, register), ("poll", 200, session)], .service)
        ]
        for (steps, expected) in errors {
            let script = Script(steps, invited: true)
            let failed = controller(script, MemoryVault())
            failed.start()
            await failed.job?.value
            check(failed.issue == expected && failed.identity == nil)
            check(FileManager.default.fileExists(atPath: file.path))
            await script.done()
        }
        let failedLaunch = Script([initial, stop], invited: true)
        let closed = controller(failedLaunch, MemoryVault(), browser: false)
        closed.start()
        await closed.job?.value
        check(closed.issue == .browser)
        await failedLaunch.done()

        let remote = Script([("session", 0, ""), ("logout", 0, "")])
        let unreachable = controller(remote, memory)
        unreachable.resume()
        await unreachable.job?.value
        check(unreachable.issue == .offline && unreachable.canRetrySession)
        try render(unreachable, "offline")
        unreachable.signOut()
        await unreachable.job?.value
        check(unreachable.issue == .localLogout)
        check(await memory.saved == nil)
        await remote.done()

        let expiredVault = MemoryVault(token)
        let expired = controller(Script([("session", 401, "")]), expiredVault)
        expired.resume()
        await expired.job?.value
        check(expired.issue == .expiredSession)
        check(await expiredVault.saved == nil)
        let rollback = Script([("device", 200, register), ("poll", 200, approved), ("logout", 200, #"{"ok":true}"#)],
                              invited: true)
        let denied = controller(rollback, MemoryVault(failSave: true))
        denied.start()
        await denied.job?.value
        check(denied.issue == .keychain && denied.identity == nil)
        await rollback.done()
        print("Astra passkey checks passed with synthetic requests, invitations and sessions")
    }
}
