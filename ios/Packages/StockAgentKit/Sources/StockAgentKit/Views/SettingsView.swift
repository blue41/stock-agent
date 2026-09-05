import SwiftUI

struct SettingsView: View {
    var body: some View {
        NavigationStack {
            SettingsForm(showIntro: false)
                .navigationTitle("Settings")
        }
    }
}

/// Server URL, reporting timezone, and per-account tokens. Shared by the
/// onboarding screen and the Settings tab.
struct SettingsForm: View {
    @EnvironmentObject private var settings: ServerSettings
    let showIntro: Bool

    @State private var urlText = ""
    @State private var testing = false
    @State private var testResult: String?
    @State private var useDeviceTZ = true
    @State private var tzText = ""
    @State private var accounts: [Account] = []

    var body: some View {
        Form {
            if showIntro {
                Section {
                    Text("Point the app at a running stock-agent server. On the same Wi-Fi as your Mac, that is its LAN address on port 8642, for example 192.168.1.20:8642.")
                        .font(.footnote)
                }
            }
            Section("Server") {
                TextField("192.168.1.20:8642", text: $urlText)
                    .autocorrectionDisabled()
                    .platformURLKeyboard()
                    .onSubmit { Task { await saveAndTest() } }
                Button {
                    Task { await saveAndTest() }
                } label: {
                    HStack {
                        Text("Save and test connection")
                        if testing { Spacer(); ProgressView() }
                    }
                }
                .disabled(testing || ServerSettings.parseURL(urlText) == nil)
                if let testResult {
                    Text(testResult).font(.footnote).foregroundStyle(.secondary)
                }
            }
            Section {
                Toggle("Use device timezone", isOn: $useDeviceTZ)
                    .onChange(of: useDeviceTZ) { _, on in
                        if on { settings.timezoneID = "" }
                    }
                if !useDeviceTZ {
                    TextField("America/New_York", text: $tzText)
                        .autocorrectionDisabled()
                        .platformNoCapitalization()
                        .onSubmit { applyTimezone() }
                    if TimeZone(identifier: tzText) == nil && !tzText.isEmpty {
                        Text("Unknown timezone identifier").font(.footnote).foregroundStyle(.orange)
                    }
                }
            } header: {
                Text("Reporting timezone")
            } footer: {
                Text("Performance windows use local calendar days in this zone (currently \(settings.timeZone.identifier)). Market hours are always US Eastern.")
            }
            Section {
                if accounts.isEmpty {
                    Text("Connect to a server to list its accounts.").foregroundStyle(.secondary)
                }
                ForEach(accounts) { acct in
                    TokenRow(account: acct)
                }
            } header: {
                Text("Account tokens")
            } footer: {
                Text("Only needed for accounts that have a token issued (stock-agent token issue <account>). A human account's journal is private once it has one. Tokens are stored in the Keychain.")
            }
            Section {
                Text("Paper trading on real market data. Nothing here places real orders, and AI output is educational, not advice.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
        }
        .onAppear {
            urlText = settings.serverURLString
            useDeviceTZ = settings.timezoneID.isEmpty
            tzText = settings.timezoneID
            Task { await loadAccounts() }
        }
    }

    private func saveAndTest() async {
        guard let url = ServerSettings.parseURL(urlText) else { return }
        settings.serverURLString = url.absoluteString
        testing = true
        defer { testing = false }
        guard let client = settings.makeClient() else { return }
        do {
            let m = try await client.market()
            testResult = "Connected. Market is \(m.open ? "open" : "closed")."
            await loadAccounts()
        } catch {
            testResult = error.localizedDescription
        }
    }

    private func applyTimezone() {
        if TimeZone(identifier: tzText) != nil { settings.timezoneID = tzText }
    }

    private func loadAccounts() async {
        guard let client = settings.makeClient() else { return }
        accounts = (try? await client.accounts()) ?? []
    }
}

struct TokenRow: View {
    @EnvironmentObject private var settings: ServerSettings
    let account: Account
    @State private var draft = ""
    @State private var hasToken = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(account.name)
                if account.isAI { Image(systemName: "sparkles").foregroundStyle(.purple) }
                Spacer()
                if hasToken {
                    Label("saved", systemImage: "checkmark.circle.fill")
                        .font(.caption).foregroundStyle(.green)
                    Button("Clear") { save(nil) }.font(.caption)
                }
            }
            HStack {
                SecureField("sa_…", text: $draft)
                    .platformNoCapitalization()
                    .onSubmit { save(draft) }
                Button("Save") { save(draft) }
                    .disabled(draft.isEmpty)
            }
        }
        .onAppear { hasToken = settings.tokens.token(for: account.name) != nil }
    }

    private func save(_ token: String?) {
        settings.tokens.set(token, for: account.name)
        hasToken = token.map { !$0.isEmpty } ?? false
        draft = ""
    }
}
