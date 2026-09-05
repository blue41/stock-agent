import Foundation

// Codable mirrors of the JSON served by `web/app.py`. Keys are snake_case on
// the wire; `APIClient.decoder` converts them. Timestamps stay as the ISO
// strings the server sends and are parsed on demand via `Fmt`.

/// One row of `GET /api/accounts`.
public struct Account: Codable, Identifiable, Hashable {
    public var id: String { name }
    public let name: String
    /// "HUMAN" or "AI" — special accounts are identified by kind, never name.
    public let kind: String
    public let isDefault: Bool
    public let portfolios: [String]

    public var isAI: Bool { kind.uppercased() == "AI" }
}

/// A live-valued holding inside `PortfolioDetail`. Price fields are optional:
/// the server sends null when the quote path is rate-limited.
public struct Position: Codable, Identifiable, Hashable {
    public var id: String { ticker }
    public let ticker: String
    public let quantity: Double
    public let avgCost: Double
    public var price: Double?
    public var previousClose: Double?
    public var marketValue: Double?
    public var unrealizedPl: Double?
    public var unrealizedPlPct: Double?

    public var costBasis: Double { quantity * avgCost }

    /// Re-value at a new price (a live tick), keeping the derived fields in
    /// step the same way the server computes them.
    public mutating func revalue(at newPrice: Double) {
        price = newPrice
        let mv = quantity * newPrice
        marketValue = mv
        unrealizedPl = mv - costBasis
        unrealizedPlPct = costBasis != 0 ? (mv - costBasis) / costBasis * 100 : nil
    }
}

/// `GET /api/portfolios/{name}`.
public struct PortfolioDetail: Codable, Hashable {
    public let name: String
    public let cash: Double
    public var holdingsValue: Double
    public var totalValue: Double
    public let initialCash: Double
    public var totalPl: Double
    public var totalPlPct: Double?
    public let createdAt: String
    public var positions: [Position]

    /// Apply a live tick to the matching position and recompute totals.
    /// Returns false when the tick has no price or no position matches.
    @discardableResult
    public mutating func apply(_ tick: Tick) -> Bool {
        guard let price = tick.price,
              let idx = positions.firstIndex(where: { $0.ticker == tick.ticker })
        else { return false }
        positions[idx].revalue(at: price)
        // Positions without a price contribute nothing, matching the server.
        holdingsValue = positions.compactMap(\.marketValue).reduce(0, +)
        totalValue = cash + holdingsValue
        totalPl = totalValue - initialCash
        totalPlPct = initialCash != 0 ? totalPl / initialCash * 100 : nil
        return true
    }
}

/// `GET /api/orders?portfolio=` — orders queued while the market is closed.
public struct PendingOrder: Codable, Identifiable, Hashable {
    public let id: Int
    public let ticker: String
    public let side: String
    public let quantity: Double
    public let createdAt: String
}

/// `GET /api/performance` — windowed gain/loss with the daily value series.
public struct PerformanceReport: Codable, Hashable {
    public let portfolio: String
    public let start: String
    public let end: String
    public let startValue: Double
    public let endValue: Double
    public let totalGain: Double
    public let totalGainPct: Double?
    public let byTicker: [TickerPerformance]
    public let series: [SeriesPoint]
    public let benchmark: String?
    public let benchmarkReturnPct: Double?
    public let alphaPct: Double?
    public let risk: RiskMetrics?
    public let exposure: Exposure?
}

public struct TickerPerformance: Codable, Identifiable, Hashable {
    public var id: String { ticker }
    public let ticker: String
    public let startValue: Double
    public let endValue: Double
    public let netInvested: Double
    public let gain: Double
    public let gainPct: Double?
    public let price: Double?
}

/// One day of portfolio value. `date` is a local calendar day (YYYY-MM-DD)
/// in the reporting timezone the request asked for.
public struct SeriesPoint: Codable, Identifiable, Hashable {
    public var id: String { date }
    public let date: String
    public let value: Double

    public var day: Date { Fmt.day(date) ?? .distantPast }
}

/// Subset of the server's risk payload. Numbers are decoded as Double so an
/// integer-or-float field never breaks decoding.
public struct RiskMetrics: Codable, Hashable {
    public let days: Double?
    public let totalReturnPct: Double?
    public let annualizedReturnPct: Double?
    public let volatilityPct: Double?
    public let sharpe: Double?
    public let sortino: Double?
    public let calmar: Double?
    public let maxDrawdownPct: Double?
    public let maxDrawdownValue: Double?
    public let currentDrawdownPct: Double?
    public let bestDayPct: Double?
    public let worstDayPct: Double?
    public let positiveDays: Double?
    public let negativeDays: Double?
    public let beta: Double?
    public let correlation: Double?
}

public struct Exposure: Codable, Hashable {
    public let cash: Double
    public let cashPct: Double?
    public let investedPct: Double?
    public let positions: Int
    public let topTicker: String?
    public let topWeightPct: Double?
    public let concentration: Double?
}

/// `GET /api/market`. Market hours are always US Eastern on the server.
public struct MarketStatus: Codable, Hashable {
    public let open: Bool
    public let marketTimezone: String
    public let vix: VIX?

    public struct VIX: Codable, Hashable {
        public let level: Double?
        public let changePct: Double?
    }
}

/// One item of the unified journal feed (`GET /api/journal`,
/// `GET /api/journal/agents`): notes, AI rounds, activity events, and trades
/// merged at read time by the server.
public struct JournalItem: Codable, Identifiable, Hashable {
    public var id: String { "\(at)|\(type)|\(title ?? "")|\(account ?? "")" }
    /// "journal" or "trade".
    public let type: String
    /// "note", "ai_round", "activity", or "trade".
    public let kind: String
    public let title: String?
    public let body: String?
    public let summary: JournalSummary?
    public let at: String
    /// Present on the fleet feed only.
    public let account: String?

    public var date: Date? { Fmt.timestamp(at) }
    public var isTrade: Bool { type == "trade" }
}

/// AI digest stored on a journal entry. Null when not yet summarized or when
/// the entry was too short to summarize.
public struct JournalSummary: Codable, Hashable {
    public let sentence: String?
    public let points: [String]?
}

/// `GET /api/journal/agents`.
public struct AgentsJournal: Codable, Hashable {
    public let accounts: [AgentInfo]
    public let items: [JournalItem]
}

public struct AgentInfo: Codable, Identifiable, Hashable {
    public var id: String { name }
    public let name: String
    public let kind: String
    public let portfolios: [String]
    public let entries: Int
}

/// A push from `/ws/prices`. A remembered tick is not a live price: callers
/// must check `isFresh` before rendering it as one.
public struct Tick: Codable, Hashable {
    public let ticker: String
    public let price: Double?
    public let changePct: Double?
    public let at: String

    public init(ticker: String, price: Double?, changePct: Double?, at: String) {
        self.ticker = ticker
        self.price = price
        self.changePct = changePct
        self.at = at
    }

    /// Same 2-minute cap the web dashboard applies to stale pushes.
    public static let maxAge: TimeInterval = 120

    public func isFresh(now: Date = Date(), maxAge: TimeInterval = Tick.maxAge) -> Bool {
        guard let sent = Fmt.timestamp(at) else { return false }
        return now.timeIntervalSince(sent) <= maxAge
    }
}
