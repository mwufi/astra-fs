import AppKit
import SwiftUI

// Signing in has no reference to Workspace or its saved drives. Only an
// explicit Open action in the workspace UI can start an R2 session.
@MainActor
final class AccountSignIn: ObservableObject {
    enum Stage: Equatable {
        case idle, checking, starting, comparing(AccountChallenge), cancelling, saving, signingOut
    }

    @Published private(set) var stage: Stage = .idle
    @Published private(set) var identity: AccountIdentity?
    @Published private(set) var issue: AccountIssue?
    private(set) var job: Task<Void, Never>?
    private let api: AccountAPI?
    private let vault: any AccountVault
    private let directory: URL?
    private let openBrowser: @MainActor (URL) -> Bool
    private var openedWelcome = false
    private var token: String?
    private var expiry: Task<Void, Never>?
    private var pendingVerifier: String?
    private var cancellation: Task<Void, Error>?
    private var usedInvitation = false

    var available: Bool { api != nil }
    var canRetrySession: Bool { token != nil && identity == nil }
    var canSkipInvite: Bool {
        issue == .unsafeInvite || issue == .invalidInvite ||
            (usedInvitation && (issue == .alreadyApproved || issue == .unconfirmedCancellation))
    }

    init(api: AccountAPI? = AstraService.configured.map { AccountAPI(service: $0) },
         vault: any AccountVault = AccountKeychain(), invitationDirectory: URL? = nil,
         openBrowser: @escaping @MainActor (URL) -> Bool = { NSWorkspace.shared.open($0) }) {
        self.api = api
        self.vault = vault
        directory = invitationDirectory
        self.openBrowser = openBrowser
    }

    private func run(_ start: Stage, _ operation: @escaping @MainActor (AccountAPI) async throws -> Void) {
        guard let api, job == nil else { return }
        stage = start
        issue = nil
        job = Task {
            do {
                try Task.checkCancellation()
                try await operation(api)
            } catch {
                if !Task.isCancelled { issue = error as? AccountIssue ?? .service }
            }
            // Keep ownership through cancellation and any late session
            // cleanup. A new attempt cannot inherit a previous job’s reply.
            stage = .idle
            job = nil
        }
    }

    private func accept(_ identity: AccountIdentity, token: String, api: AccountAPI) {
        self.token = token
        self.identity = identity
        expiry?.cancel()
        expiry = Task { [weak self] in
            while !Task.isCancelled {
                let seconds = identity.expires - api.now()
                if seconds <= 0 {
                    self?.identity = nil
                    self?.token = nil
                    self?.issue = .expiredSession
                    return
                }
                try? await Task.sleep(for: .seconds(min(seconds, 3600)))
            }
        }
    }

    func welcome(launchingDrive: Bool) {
        let first = !openedWelcome
        openedWelcome = true
        if first && launchingDrive { return }
        if identity == nil && issue == nil { resume() }
    }

    func resume() {
        guard identity == nil else { return }
        run(.checking) { [self] api in
            guard let stored = try await vault.load(api.service) else { return }
            try Task.checkCancellation()
            token = stored
            do {
                let user = try await api.session(stored)
                try Task.checkCancellation()
                accept(user, token: stored, api: api)
            } catch AccountIssue.expiredSession {
                try await vault.remove(api.service)
                token = nil
                throw AccountIssue.expiredSession
            }
        }
    }

    func start(skipInvite: Bool = false) {
        guard identity == nil, token == nil else { return }
        run(.starting) { [self] api in
            let store = AccountInvitation.Store(service: api.service, directory: directory)
            let invitation = try skipInvite ? nil : store.load()
            usedInvitation = invitation != nil
            let verifier = try AstraService.verifier()
            defer { pendingVerifier = nil; cancellation = nil }
            let challenge: AccountChallenge, user: AccountIdentity, session: String
            do {
                let page: URL
                (challenge, page) = try await api.begin(verifier: verifier, invitation: invitation)
                try Task.checkCancellation()
                pendingVerifier = verifier
                stage = .comparing(challenge)
                guard openBrowser(page) else {
                    stage = .cancelling
                    try? await api.cancel(verifier: verifier)
                    throw AccountIssue.browser
                }
                (user, session) = try await api.poll(verifier: verifier, challenge: challenge)
            } catch where Task.isCancelled {
                // If cancelled during startup, wait for /device to finish
                // before cancelling. Otherwise cancel() already sent it.
                let stop = cancellation ?? Task { try await api.cancel(verifier: verifier) }
                do { try await stop.value }
                catch AccountIssue.expired { issue = .expired }
                catch AccountIssue.alreadyApproved { issue = .alreadyApproved }
                catch { issue = .unconfirmedCancellation }
                return
            }
            if Task.isCancelled {
                // The poll consumed the request before cancellation arrived.
                // Never save this session or remove the local invitation.
                let revoke = Task { try await api.logout(session) }
                _ = await cancellation?.result
                do {
                    try await revoke.value
                    issue = .alreadyApproved
                } catch AccountIssue.expiredSession { issue = .alreadyApproved }
                catch { issue = .unconfirmedCancellation }
                return
            }
            stage = .saving
            if challenge.state == .register, let invitation {
                do { try store.consume(invitation) }
                catch { issue = .staleInvite }
            }
            do {
                try await vault.save(session, for: api.service)
            } catch {
                try? await api.logout(session)
                throw AccountIssue.keychain
            }
            accept(user, token: session, api: api)
        }
    }

    func cancel() {
        switch stage {
        case .starting, .comparing:
            stage = .cancelling
            if let api, let verifier = pendingVerifier {
                cancellation = Task { try await api.cancel(verifier: verifier) }
            }
            job?.cancel()
        default: break
        }
    }

    func signOut() {
        guard let session = token else { return }
        run(.signingOut) { [self] api in
            var warning: AccountIssue?
            do { try await api.logout(session) }
            catch AccountIssue.expiredSession {}
            catch { warning = .localLogout }
            expiry?.cancel()
            identity = nil
            try await vault.remove(api.service)
            token = nil
            issue = warning
        }
    }

    deinit { expiry?.cancel() }
}

struct AccountBadge: View {
    @ObservedObject var account: AccountSignIn

    var body: some View {
        if let user = account.identity {
            HStack(spacing: 12) {
                Image(systemName: "person.crop.circle.badge.checkmark")
                    .font(.system(size: 28)).foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 3) {
                    Text("Signed in to Astra").font(.headline)
                    Text("Account ending in \(user.account.suffix(6))").font(.callout).foregroundStyle(.secondary)
                }
                Spacer()
                Button("Sign Out") { account.signOut() }
                    .controlSize(.regular).disabled(account.stage != .idle)
                    .accessibilityLabel("Sign out of Astra")
            }
        }
    }
}

struct AccountPanel: View {
    @ObservedObject var account: AccountSignIn
    var workspaceOpen = false
    var r2Available = false

    private var signedInGuidance: String {
        if workspaceOpen {
            return "Your current workspace stays open. Astra sign-in doesn’t change its storage access."
        }
        if r2Available {
            return "Next, open a saved R2 workspace or connect your private bucket below. Then open its Finder drive to see real files."
        }
        return "Choose a workspace on this Mac. Your drives and R2 keys stay separate from your Astra account."
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            switch account.stage {
            case .idle:
                if account.identity != nil {
                    AccountBadge(account: account)
                    Text(signedInGuidance)
                        .font(.callout).foregroundStyle(.secondary)
                } else if account.canRetrySession {
                    Text("Check your Astra session").font(.title2.bold())
                    HStack {
                        Button("Try Again") { account.resume() }.buttonStyle(.borderedProminent)
                        Button("Sign Out") { account.signOut() }
                    }
                } else {
                    Text(workspaceOpen ? "Sign in to Astra" : "Welcome to Astra FS")
                        .font(.system(size: workspaceOpen ? 22 : 27, weight: .semibold))
                    Text(workspaceOpen
                         ? "Your workspace stays open. Signing in won’t change its access keys."
                         : "Use your browser to sign in or accept an invitation.")
                        .foregroundStyle(.secondary)
                    Button { account.start() } label: {
                        Label("Sign in with a passkey", systemImage: "person.badge.key.fill")
                            .fontWeight(.medium).frame(maxWidth: .infinity).padding(.vertical, 3)
                    }.buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction)
                }
            case .comparing(let challenge):
                Text(challenge.state == .register ? "Create your passkey" : "Check your browser")
                    .font(.title.bold())
                Text("Only approve the request if this code matches the one in your browser.")
                    .foregroundStyle(.secondary)
                Text(challenge.code.prefix(3) + " " + challenge.code.suffix(3))
                    .font(.system(size: 32, weight: .semibold, design: .monospaced)).tracking(4)
                    .accessibilityLabel(challenge.code.map(String.init).joined(separator: " "))
                    .frame(maxWidth: .infinity).padding(.vertical, 12)
                    .background(Color.accentColor.opacity(0.09), in: RoundedRectangle(cornerRadius: 12))
                HStack {
                    ProgressView().controlSize(.small)
                    Text("Waiting for approval…").font(.callout).foregroundStyle(.secondary)
                    Spacer()
                    cancelButton
                }
            case .checking, .starting, .cancelling, .saving, .signingOut:
                HStack {
                    ProgressView().controlSize(.small)
                    Text(account.stage == .signingOut ? "Signing out…" :
                            account.stage == .cancelling ? "Cancelling… Close any Astra sign-in tab." :
                            account.stage == .starting ? "Opening your browser…" :
                            account.stage == .saving ? "Saving your session…" : "Checking your session…")
                    Spacer()
                    if account.stage == .starting { cancelButton }
                }
            }
            if let issue = account.issue {
                Label(issue.message, systemImage: "exclamationmark.triangle")
                    .font(.callout).foregroundStyle(.secondary)
                if account.canSkipInvite {
                    Button("Use an existing passkey instead") { account.start(skipInvite: true) }
                        .buttonStyle(.link).controlSize(.regular)
                }
            }
        }.fixedSize(horizontal: false, vertical: true)
    }

    private var cancelButton: some View {
        Button("Cancel") { account.cancel() }.controlSize(.regular).keyboardShortcut(.cancelAction)
    }
}
