import SwiftUI

/// Performance window presets. Boundaries are local calendar days in the
/// reporting timezone, matching the web dashboard.
enum PerfWindow: String, CaseIterable, Identifiable {
    case w1 = "1W", m1 = "1M", m3 = "3M", ytd = "YTD", all = "All"
    var id: String { rawValue }

    /// nil means "since the portfolio existed".
    func startDate(now: Date, tz: TimeZone) -> Date? {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = tz
        switch self {
        case .w1: return cal.date(byAdding: .day, value: -7, to: now)
        case .m1: return cal.date(byAdding: .month, value: -1, to: now)
        case .m3: return cal.date(byAdding: .month, value: -3, to: now)
        case .ytd: return cal.date(from: cal.dateComponents([.year], from: now))
        case .all: return nil
        }
    }
}

@MainActor
final class PortfolioViewModel: ObservableObject {
    let name: String
    @Published var detail: PortfolioDetail?
    @Published var orders: [PendingOrder] = []
    @Published var performance: PerformanceReport?
    @Published var error: String?
    @Published var perfError: String?
    @Published var window: PerfWindow = .m1
    @Published var lastTick: Date?

    let stream = PriceStream()

    init(name: String) {
        self.name = name
    }

    func refresh(client: APIClient) async {
        do {
            let d = try await client.portfolio(name)
            detail = d
            error = nil
            stream.subscribe(d.positions.map(\.ticker))
        } catch {
            self.error = error.localizedDescription
        }
        orders = (try? await client.orders(portfolio: name)) ?? []
    }

    func loadPerformance(client: APIClient, tz: TimeZone) async {
        let from = window.startDate(now: Date(), tz: tz).map { Fmt.dayString($0, tz: tz) }
        do {
            performance = try await client.performance(portfolio: name, from: from, tz: tz.identifier)
            perfError = nil
        } catch {
            perfError = error.localizedDescription
        }
    }

    func startStream(baseURL: URL) {
        stream.onTick = { [weak self] tick in
            guard let self else { return }
            if self.detail?.apply(tick) == true { self.lastTick = Date() }
        }
        stream.connect(baseURL: baseURL, tickers: detail?.positions.map(\.ticker) ?? [])
    }

    func stopStream() {
        stream.disconnect()
    }

    var isLive: Bool {
        guard let lastTick else { return false }
        return Date().timeIntervalSince(lastTick) <= Tick.maxAge
    }
}

struct PortfolioView: View {
    @EnvironmentObject private var settings: ServerSettings
    @StateObject private var vm: PortfolioViewModel

    init(name: String) {
        _vm = StateObject(wrappedValue: PortfolioViewModel(name: name))
    }

    var body: some View {
        List {
            if let error = vm.error {
                Section { ErrorRow(message: error) }
            }
            if let d = vm.detail {
                Section { SummaryHeader(detail: d, live: vm.isLive) }
            }
            Section("Performance") {
                Picker("Window", selection: $vm.window) {
                    ForEach(PerfWindow.allCases) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                if let p = vm.performance {
                    PerformanceChartView(report: p)
                    PerformanceSummary(report: p)
                } else if let e = vm.perfError {
                    ErrorRow(message: e)
                } else {
                    ProgressView().frame(maxWidth: .infinity)
                }
            }
            if let d = vm.detail {
                Section("Positions") {
                    if d.positions.isEmpty {
                        Text("No open positions").foregroundStyle(.secondary)
                    }
                    ForEach(d.positions) { PositionRow(position: $0) }
                }
            }
            if !vm.orders.isEmpty {
                Section("Pending orders") {
                    ForEach(vm.orders) { OrderRow(order: $0) }
                }
            }
            if let risk = vm.performance?.risk {
                Section("Risk") {
                    RiskGrid(risk: risk, exposure: vm.performance?.exposure)
                }
            }
        }
        .navigationTitle(vm.name)
        .refreshable { await reload() }
        .task {
            await reload()
            if let base = settings.baseURL { vm.startStream(baseURL: base) }
            await poll()
        }
        .task(id: vm.window) {
            guard let client = settings.makeClient() else { return }
            await vm.loadPerformance(client: client, tz: settings.timeZone)
        }
        .onDisappear { vm.stopStream() }
    }

    private func reload() async {
        guard let client = settings.makeClient() else { return }
        await vm.refresh(client: client)
    }

    /// Same cadence idea as the dashboard's REST polling; ticks fill the gaps.
    private func poll() async {
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(15))
            guard !Task.isCancelled else { return }
            await reload()
        }
    }
}

struct SummaryHeader: View {
    let detail: PortfolioDetail
    let live: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.money(detail.totalValue))
                    .font(.system(size: 34, weight: .semibold, design: .rounded).monospacedDigit())
                Spacer()
                if live {
                    Label("Live", systemImage: "dot.radiowaves.left.and.right")
                        .font(.caption).foregroundStyle(.green)
                }
            }
            HStack(spacing: 6) {
                Text(Fmt.signedMoney(detail.totalPl))
                Text("(\(Fmt.pct(detail.totalPlPct)))")
            }
            .font(.body.monospacedDigit())
            .foregroundStyle(Color.pl(detail.totalPl))
            HStack {
                Stat(label: "Cash", value: Fmt.money(detail.cash))
                Stat(label: "Holdings", value: Fmt.money(detail.holdingsValue))
                Stat(label: "Started with", value: Fmt.money(detail.initialCash))
            }
        }
        .padding(.vertical, 4)
    }
}

struct PerformanceSummary: View {
    let report: PerformanceReport

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Text(Fmt.signedMoney(report.totalGain))
                Text("(\(Fmt.pct(report.totalGainPct)))")
                Spacer()
                Text("\(report.start) → \(report.end)")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .font(.body.monospacedDigit())
            .foregroundStyle(Color.pl(report.totalGain))
            if let bench = report.benchmark, let b = report.benchmarkReturnPct {
                HStack(spacing: 12) {
                    Text("\(bench) \(Fmt.pct(b))")
                    if let a = report.alphaPct {
                        Text("alpha \(Fmt.pct(a))").foregroundStyle(Color.pl(a))
                    }
                }
                .font(.caption.monospacedDigit())
                .foregroundStyle(.secondary)
            }
        }
    }
}

struct PositionRow: View {
    let position: Position

    var body: some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text(position.ticker).font(.headline)
                Text("\(Fmt.qty(position.quantity)) @ \(Fmt.money(position.avgCost))")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 2) {
                Text(Fmt.money(position.price)).font(.body.monospacedDigit())
                HStack(spacing: 4) {
                    Text(Fmt.signedMoney(position.unrealizedPl))
                    Text(Fmt.pct(position.unrealizedPlPct))
                }
                .font(.caption.monospacedDigit())
                .foregroundStyle(Color.pl(position.unrealizedPl))
            }
        }
    }
}

struct OrderRow: View {
    let order: PendingOrder

    var body: some View {
        HStack {
            Text("\(order.side.uppercased()) \(Fmt.qty(order.quantity)) \(order.ticker)")
                .font(.body.monospacedDigit())
            Spacer()
            Text("queued \(Fmt.relative(Fmt.timestamp(order.createdAt)))")
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}

struct RiskGrid: View {
    let risk: RiskMetrics
    let exposure: Exposure?

    private let columns = [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())]

    var body: some View {
        LazyVGrid(columns: columns, alignment: .leading, spacing: 12) {
            Stat(label: "Sharpe", value: Fmt.number(risk.sharpe))
            Stat(label: "Sortino", value: Fmt.number(risk.sortino))
            Stat(label: "Volatility", value: Fmt.plainPct(risk.volatilityPct, digits: 1))
            Stat(label: "Max drawdown", value: Fmt.pct(risk.maxDrawdownPct.map { -abs($0) }, digits: 1), tint: .red)
            Stat(label: "Best day", value: Fmt.pct(risk.bestDayPct), tint: Color.pl(risk.bestDayPct))
            Stat(label: "Worst day", value: Fmt.pct(risk.worstDayPct), tint: Color.pl(risk.worstDayPct))
            Stat(label: "Beta", value: Fmt.number(risk.beta))
            if let exposure {
                Stat(label: "Cash", value: Fmt.plainPct(exposure.cashPct, digits: 0))
                Stat(label: "Top holding", value: exposure.topTicker.map { "\($0) \(Fmt.plainPct(exposure.topWeightPct, digits: 0))" } ?? Fmt.missing)
            }
        }
        .padding(.vertical, 4)
    }
}
