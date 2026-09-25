import SwiftUI

/// Home tab: every account with its portfolios and a journal link, plus the
/// market-hours chip in the toolbar.
struct AccountsView: View {
    @EnvironmentObject private var settings: ServerSettings
    @State private var accounts: [Account] = []
    @State private var market: MarketStatus?
    @State private var error: String?
    @State private var loading = false

    enum Route: Hashable {
        case portfolio(String)
        case journal(Account)
    }

    var body: some View {
        NavigationStack {
            List {
                if let error {
                    Section { ErrorRow(message: error, hint: "Check the server URL in Settings.") }
                }
                ForEach(accounts) { acct in
                    Section {
                        ForEach(acct.portfolios, id: \.self) { name in
                            NavigationLink(value: Route.portfolio(name)) {
                                Label(name, systemImage: "briefcase")
                            }
                        }
                        NavigationLink(value: Route.journal(acct)) {
                            Label("Journal", systemImage: "book")
                        }
                    } header: {
                        HStack {
                            Text(acct.name)
                            if acct.isAI {
                                Image(systemName: "sparkles").foregroundStyle(.purple)
                            }
                            if acct.isDefault {
                                Text("default").font(.caption2).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }
            .navigationTitle("Portfolios")
            .toolbar {
                ToolbarItem { MarketChip(market: market) }
            }
            .navigationDestination(for: Route.self) { route in
                switch route {
                case .portfolio(let name): PortfolioView(name: name)
                case .journal(let acct): JournalView(account: acct)
                }
            }
            .overlay {
                if accounts.isEmpty && loading { ProgressView() }
            }
            .refreshable { await load() }
            .task { await load() }
        }
    }

    private func load() async {
        guard let client = settings.makeClient() else { return }
        loading = true
        defer { loading = false }
        do {
            async let a = client.accounts()
            async let m = client.market()
            accounts = try await a
            market = try? await m
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}

struct MarketChip: View {
    let market: MarketStatus?

    var body: some View {
        if let market {
            HStack(spacing: 6) {
                Circle()
                    .fill(market.open ? Color.green : Color.secondary)
                    .frame(width: 8, height: 8)
                Text(market.open ? "Open" : "Closed")
                if let vix = market.vix?.level {
                    Text("VIX \(Fmt.number(vix, digits: 1))")
                        .foregroundStyle(.secondary)
                }
            }
            .font(.caption)
        }
    }
}
