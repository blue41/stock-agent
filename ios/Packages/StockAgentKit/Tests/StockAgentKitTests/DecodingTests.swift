import Foundation
import Testing
@testable import StockAgentKit

// Fixtures are copied from the shapes `web/app.py` serializes, including the
// nulls the server sends when the quote path is rate-limited.

private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
    try APIClient.decoder.decode(T.self, from: Data(json.utf8))
}

@Test func decodesAccounts() throws {
    let json = """
    [{"name": "Main", "kind": "HUMAN", "is_default": true, "portfolios": ["Main"]},
     {"name": "AI Trader", "kind": "AI", "is_default": false, "portfolios": ["AI Fund"]}]
    """
    let accounts = try decode([Account].self, json)
    #expect(accounts.count == 2)
    #expect(accounts[0].isDefault)
    #expect(!accounts[0].isAI)
    #expect(accounts[1].isAI)
    #expect(accounts[1].portfolios == ["AI Fund"])
}

private let portfolioJSON = """
{"name": "Main", "cash": 5000.0, "holdings_value": 1500.0, "total_value": 6500.0,
 "initial_cash": 6000.0, "total_pl": 500.0, "total_pl_pct": 8.333333,
 "created_at": "2026-01-05T14:30:00.123456+00:00",
 "positions": [
   {"ticker": "AAPL", "quantity": 10, "avg_cost": 100.0, "price": 150.0, "previous_close": 148.0,
    "market_value": 1500.0, "unrealized_pl": 500.0, "unrealized_pl_pct": 50.0},
   {"ticker": "MSFT", "quantity": 2.5, "avg_cost": 400.0, "price": null, "previous_close": null,
    "market_value": null, "unrealized_pl": null, "unrealized_pl_pct": null}
 ]}
"""

@Test func decodesPortfolioWithNullPrices() throws {
    let p = try decode(PortfolioDetail.self, portfolioJSON)
    #expect(p.positions.count == 2)
    #expect(p.positions[1].price == nil)
    #expect(p.positions[1].marketValue == nil)
    #expect(p.positions[1].costBasis == 1000)
    #expect(Fmt.timestamp(p.createdAt) != nil)
}

@Test func applyingATickRevaluesAndRecomputesTotals() throws {
    var p = try decode(PortfolioDetail.self, portfolioJSON)
    let now = ISO8601DateFormatter().string(from: Date())
    let applied = p.apply(Tick(ticker: "MSFT", price: 500, changePct: 1.0, at: now))
    #expect(applied)
    let msft = p.positions[1]
    #expect(msft.price == 500)
    #expect(msft.marketValue == 1250)
    #expect(msft.unrealizedPl == 250)
    #expect(msft.unrealizedPlPct == 25)
    #expect(p.holdingsValue == 2750)
    #expect(p.totalValue == 7750)
    #expect(p.totalPl == 1750)
}

@Test func ticksWithoutPriceOrPositionAreIgnored() throws {
    var p = try decode(PortfolioDetail.self, portfolioJSON)
    let now = ISO8601DateFormatter().string(from: Date())
    let noPrice = p.apply(Tick(ticker: "AAPL", price: nil, changePct: nil, at: now))
    let noPosition = p.apply(Tick(ticker: "TSLA", price: 1, changePct: nil, at: now))
    #expect(!noPrice)
    #expect(!noPosition)
    #expect(p.totalValue == 6500)
}

@Test func staleTicksAreNotFresh() {
    let now = Date()
    let iso = ISO8601DateFormatter()
    let fresh = Tick(ticker: "AAPL", price: 1, changePct: nil, at: iso.string(from: now.addingTimeInterval(-60)))
    let stale = Tick(ticker: "AAPL", price: 1, changePct: nil, at: iso.string(from: now.addingTimeInterval(-121)))
    let garbage = Tick(ticker: "AAPL", price: 1, changePct: nil, at: "yesterday")
    #expect(fresh.isFresh(now: now))
    #expect(!stale.isFresh(now: now))
    #expect(!garbage.isFresh(now: now))
}

@Test func decodesPerformanceReport() throws {
    let json = """
    {"portfolio": "Main", "start": "2026-08-01", "end": "2026-09-04",
     "start_value": 6000.0, "end_value": 6500.0, "total_gain": 500.0, "total_gain_pct": 8.33,
     "by_ticker": [{"ticker": "AAPL", "start_value": 1000, "end_value": 1500, "net_invested": 0,
                    "gain": 500, "gain_pct": 50.0, "price": 150.0}],
     "series": [{"date": "2026-08-01", "value": 6000.0}, {"date": "2026-08-02", "value": 6100.5}],
     "benchmark": "SPY", "benchmark_return_pct": 2.1, "alpha_pct": 6.23,
     "risk": {"days": 34, "total_return_pct": 8.33, "annualized_return_pct": null,
              "volatility_pct": 12.5, "sharpe": 1.4, "sortino": null, "calmar": null,
              "max_drawdown_pct": -3.2, "max_drawdown_value": -200.0, "peak_date": "2026-08-10",
              "trough_date": "2026-08-14", "recovery_date": null, "current_drawdown_pct": 0.0,
              "days_since_peak": 0, "best_day_pct": 2.0, "worst_day_pct": -1.5,
              "positive_days": 20, "negative_days": 14, "beta": 0.9, "correlation": 0.7,
              "benchmark_days": 34},
     "monthly": [{"month": "2026-08", "return_pct": 1.2}],
     "exposure": {"cash": 5000.0, "cash_pct": 76.9, "invested_pct": 23.1, "positions": 1,
                  "top_ticker": "AAPL", "top_weight_pct": 23.1, "concentration": 1.0}}
    """
    let r = try decode(PerformanceReport.self, json)
    #expect(r.series.count == 2)
    #expect(r.series[1].value == 6100.5)
    #expect(r.series[0].day != .distantPast)
    #expect(r.risk?.sharpe == 1.4)
    #expect(r.risk?.days == 34)
    #expect(r.exposure?.topTicker == "AAPL")
    #expect(r.benchmark == "SPY")
}

@Test func decodesJournalFeedsWithMissingSummaries() throws {
    let json = """
    [{"type": "journal", "kind": "ai_round", "title": "Round 12", "body": "Bought AAPL.",
      "payload": {"decisions": [{"ticker": "AAPL"}]},
      "summary": {"sentence": "Added AAPL on momentum.", "points": ["p1", "p2"]},
      "at": "2026-09-04T13:00:00+00:00"},
     {"type": "trade", "kind": "trade", "title": "BUY 10 AAPL @ 150.00", "body": "",
      "payload": {"portfolio": "AI Fund"}, "summary": null, "at": "2026-09-04T12:59:00.000001+00:00"},
     {"type": "journal", "kind": "note", "title": null, "body": "hello", "payload": null,
      "summary": null, "at": "2026-09-03T12:00:00+00:00"}]
    """
    let items = try decode([JournalItem].self, json)
    #expect(items.count == 3)
    #expect(items[0].summary?.points?.count == 2)
    #expect(items[1].isTrade)
    #expect(items[1].summary == nil)
    #expect(items[2].title == nil)
    #expect(items.allSatisfy { $0.date != nil })
    #expect(Set(items.map(\.id)).count == 3)

    let fleet = try decode(AgentsJournal.self, """
    {"accounts": [{"name": "AI Trader", "kind": "AI", "portfolios": ["AI Fund"], "entries": 1}],
     "items": [{"type": "trade", "kind": "trade", "title": "t", "body": "", "payload": {},
                "at": "2026-09-04T12:59:00+00:00", "account": "AI Trader"}]}
    """)
    #expect(fleet.accounts.first?.entries == 1)
    #expect(fleet.items.first?.account == "AI Trader")
}

@Test func decodesMarketAndOrders() throws {
    let m = try decode(MarketStatus.self, """
    {"open": true, "market_timezone": "America/New_York", "vix": {"level": 15.2, "change_pct": -1.1}}
    """)
    #expect(m.open && m.vix?.level == 15.2)
    let noVix = try decode(MarketStatus.self, """
    {"open": false, "market_timezone": "America/New_York", "vix": null}
    """)
    #expect(noVix.vix == nil)
    let orders = try decode([PendingOrder].self, """
    [{"id": 7, "ticker": "NVDA", "side": "BUY", "quantity": 3, "created_at": "2026-09-04T01:00:00+00:00"}]
    """)
    #expect(orders.first?.id == 7)
}

@Test func errorDetailComesFromFastAPIBody() {
    #expect(APIClient.detail(from: Data(#"{"detail": "Token required."}"#.utf8)) == "Token required.")
    #expect(APIClient.detail(from: Data(#"{"detail": [{"loc": ["query"]}]}"#.utf8)) == nil)
    #expect(APIError(status: 401, detail: "x").needsToken)
    #expect(!APIError(status: 404, detail: "x").needsToken)
}

@Test func buildsURLsWithEncodedPathsAndSortedQuery() throws {
    let base = try #require(URL(string: "http://mac.local:8642/"))
    let u = APIClient.url(base: base, path: "/api/portfolios/My Fund", query: [:])
    #expect(u.absoluteString == "http://mac.local:8642/api/portfolios/My%20Fund")
    let q = APIClient.url(base: base, path: "/api/performance", query: ["tz": "America/Toronto", "portfolio": "Main"])
    #expect(q.absoluteString == "http://mac.local:8642/api/performance?portfolio=Main&tz=America/Toronto")
}

@Test func parsesServerURLsLeniently() {
    #expect(ServerSettings.parseURL("192.168.1.20:8642")?.absoluteString == "http://192.168.1.20:8642")
    #expect(ServerSettings.parseURL(" https://sa.example.com/dashboard?x=1 ")?.absoluteString == "https://sa.example.com")
    #expect(ServerSettings.parseURL("") == nil)
    #expect(ServerSettings.parseURL("http://") == nil)
}

@Test func socketURLSwitchesScheme() throws {
    let http = try #require(URL(string: "http://10.0.0.5:8642"))
    #expect(PriceStream.socketURL(http)?.absoluteString == "ws://10.0.0.5:8642/ws/prices")
    let https = try #require(URL(string: "https://sa.example.com"))
    #expect(PriceStream.socketURL(https)?.absoluteString == "wss://sa.example.com/ws/prices")
}

@Test func timestampsParseWithAndWithoutFractionalSeconds() {
    #expect(Fmt.timestamp("2026-09-04T13:00:00+00:00") != nil)
    #expect(Fmt.timestamp("2026-09-04T13:00:00.123456+00:00") != nil)
    #expect(Fmt.timestamp("2026-09-04T09:00:00-04:00") != nil)
    #expect(Fmt.timestamp("not a date") == nil)
}

@Test func performanceWindowsUseReportingTimezoneDays() throws {
    let tz = try #require(TimeZone(identifier: "America/Toronto"))
    // 01:30 UTC on Sept 5 is still the evening of Sept 4 in Toronto.
    let now = try #require(Fmt.timestamp("2026-09-05T01:30:00+00:00"))
    #expect(PerfWindow.all.startDate(now: now, tz: tz) == nil)
    let ytd = try #require(PerfWindow.ytd.startDate(now: now, tz: tz))
    #expect(Fmt.dayString(ytd, tz: tz) == "2026-01-01")
    let w1 = try #require(PerfWindow.w1.startDate(now: now, tz: tz))
    #expect(Fmt.dayString(w1, tz: tz) == "2026-08-28")
    let m1 = try #require(PerfWindow.m1.startDate(now: now, tz: tz))
    #expect(Fmt.dayString(m1, tz: tz) == "2026-08-04")
}

@Test func formatsMoneyAndPercentWithSigns() {
    #expect(Fmt.signedMoney(1234.5) == "+$1,234.50")
    #expect(Fmt.signedMoney(-12) == "−$12.00")
    #expect(Fmt.pct(nil) == "—")
    #expect(Fmt.pct(-0.8) == "−0.80%")
    #expect(Fmt.compactMoney(12_345) == "$12.3k")
    #expect(Fmt.compactMoney(2_500_000) == "$2.5M")
    #expect(Fmt.qty(2.5) == "2.5")
    #expect(Fmt.qty(10) == "10")
}
