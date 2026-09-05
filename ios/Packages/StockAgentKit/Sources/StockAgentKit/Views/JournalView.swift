import SwiftUI

/// One account's journal: notes, AI rounds, activity events, and trades,
/// newest first. Human accounts with an issued token need it in Settings.
struct JournalView: View {
    @EnvironmentObject private var settings: ServerSettings
    let account: Account
    @State private var items: [JournalItem] = []
    @State private var error: APIError?
    @State private var loaded = false

    var body: some View {
        List {
            if let error {
                Section {
                    ErrorRow(
                        message: error.detail,
                        hint: error.needsToken ? "Add this account's token under Settings › Account tokens." : nil
                    )
                }
            }
            if loaded && items.isEmpty && error == nil {
                Text("Nothing here yet").foregroundStyle(.secondary)
            }
            ForEach(items) { item in
                NavigationLink { JournalDetail(item: item) } label: { JournalRow(item: item) }
            }
        }
        .navigationTitle("\(account.name) journal")
        .refreshable { await load() }
        .task { await load() }
    }

    private func load() async {
        guard let client = settings.makeClient() else { return }
        do {
            items = try await client.journal(account: account.name, limit: 100)
            error = nil
        } catch let e as APIError {
            error = e
        } catch {
            self.error = APIError(status: 0, detail: error.localizedDescription)
        }
        loaded = true
    }
}

/// Every AI agent's journal in one feed (open to read: the AI journals exist
/// for observability).
struct AgentsJournalView: View {
    @EnvironmentObject private var settings: ServerSettings
    @State private var feed: AgentsJournal?
    @State private var error: String?

    var body: some View {
        NavigationStack {
            List {
                if let error { Section { ErrorRow(message: error) } }
                if let feed {
                    if feed.accounts.isEmpty {
                        Text("No AI agents yet").foregroundStyle(.secondary)
                    }
                    ForEach(feed.items) { item in
                        NavigationLink { JournalDetail(item: item) } label: {
                            JournalRow(item: item, showAccount: true)
                        }
                    }
                }
            }
            .navigationTitle("Agents")
            .refreshable { await load() }
            .task { await load() }
        }
    }

    private func load() async {
        guard let client = settings.makeClient() else { return }
        do {
            feed = try await client.agentsJournal(limit: 50)
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}

struct JournalRow: View {
    let item: JournalItem
    var showAccount = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                KindBadge(kind: item.kind)
                if showAccount, let account = item.account {
                    Text(account).font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Text(Fmt.relative(item.date)).font(.caption).foregroundStyle(.secondary)
            }
            if let title = item.title, !title.isEmpty {
                Text(title).font(.headline).lineLimit(2)
            }
            if let preview {
                Text(preview).font(.subheadline).foregroundStyle(.secondary).lineLimit(3)
            }
        }
        .padding(.vertical, 2)
    }

    private var preview: String? {
        if let s = item.summary?.sentence, !s.isEmpty { return s }
        if let b = item.body, !b.isEmpty { return b }
        return nil
    }
}

struct KindBadge: View {
    let kind: String

    private var tint: Color {
        switch kind {
        case "trade": return .blue
        case "ai_round": return .purple
        case "activity": return .gray
        default: return .orange
        }
    }

    var body: some View {
        Text(kind.replacingOccurrences(of: "_", with: " "))
            .font(.caption2.weight(.medium))
            .padding(.horizontal, 6).padding(.vertical, 2)
            .background(tint.opacity(0.15), in: Capsule())
            .foregroundStyle(tint)
    }
}

struct JournalDetail: View {
    @EnvironmentObject private var settings: ServerSettings
    let item: JournalItem

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    KindBadge(kind: item.kind)
                    if let account = item.account {
                        Text(account).font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Text(Fmt.dateTime(item.date, tz: settings.timeZone))
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let title = item.title, !title.isEmpty {
                    Text(title).font(.title3.weight(.semibold))
                }
                if let summary = item.summary, let sentence = summary.sentence, !sentence.isEmpty {
                    VStack(alignment: .leading, spacing: 6) {
                        Label("AI digest", systemImage: "sparkles")
                            .font(.caption.weight(.medium)).foregroundStyle(.purple)
                        Text(sentence)
                        ForEach(summary.points ?? [], id: \.self) { point in
                            HStack(alignment: .top, spacing: 6) {
                                Text("•")
                                Text(point)
                            }
                            .font(.subheadline)
                        }
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.purple.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
                }
                if let body = item.body, !body.isEmpty {
                    Text(body).textSelection(.enabled)
                }
            }
            .padding()
        }
        .navigationTitle(item.isTrade ? "Trade" : "Entry")
    }
}
