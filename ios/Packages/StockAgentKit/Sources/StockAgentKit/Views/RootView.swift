import SwiftUI

/// Entry point the app target embeds. Shows onboarding until a server URL is
/// configured, then the tabbed main UI.
public struct RootView: View {
    @StateObject private var settings = ServerSettings()

    public init() {}

    public var body: some View {
        Group {
            if settings.baseURL == nil {
                OnboardingView()
            } else {
                MainTabView()
            }
        }
        .environmentObject(settings)
    }
}

struct MainTabView: View {
    var body: some View {
        TabView {
            AccountsView()
                .tabItem { Label("Portfolios", systemImage: "chart.line.uptrend.xyaxis") }
            AgentsJournalView()
                .tabItem { Label("Agents", systemImage: "sparkles") }
            SettingsView()
                .tabItem { Label("Settings", systemImage: "gear") }
        }
    }
}

struct OnboardingView: View {
    var body: some View {
        NavigationStack {
            SettingsForm(showIntro: true)
                .navigationTitle("Connect")
        }
    }
}

// MARK: Shared bits

struct ErrorRow: View {
    let message: String
    var hint: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Label(message, systemImage: "exclamationmark.triangle")
                .foregroundStyle(.orange)
            if let hint {
                Text(hint).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }
}

struct Stat: View {
    let label: String
    let value: String
    var tint: Color? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.body.monospacedDigit()).foregroundStyle(tint ?? .primary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

extension Color {
    /// Green up, red down, secondary for flat or unknown.
    static func pl(_ v: Double?) -> Color {
        guard let v, v != 0 else { return .secondary }
        return v > 0 ? .green : .red
    }
}

extension View {
    @ViewBuilder func platformURLKeyboard() -> some View {
        #if os(iOS)
        self.keyboardType(.URL).textInputAutocapitalization(.never)
        #else
        self
        #endif
    }

    @ViewBuilder func platformNoCapitalization() -> some View {
        #if os(iOS)
        self.textInputAutocapitalization(.never)
        #else
        self
        #endif
    }
}
