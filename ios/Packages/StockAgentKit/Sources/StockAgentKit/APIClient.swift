import Foundation

/// An HTTP failure, carrying FastAPI's `{"detail": "..."}` message when the
/// server sent one so the UI can show the same text the CLI would.
public struct APIError: LocalizedError, Equatable {
    public let status: Int
    public let detail: String

    public init(status: Int, detail: String) {
        self.status = status
        self.detail = detail
    }

    public var errorDescription: String? { detail }
    /// 401/403: the account has an issued token and the app has none (or a
    /// wrong one) for it.
    public var needsToken: Bool { status == 401 || status == 403 }
}

/// Thin async client for the stock-agent REST API. Read-only for now; the
/// token provider supplies `Authorization: Bearer sa_…` per account for the
/// endpoints that require it (human journals).
public final class APIClient {
    public let baseURL: URL
    private let session: URLSession
    private let tokenProvider: (String) -> String?

    static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    public init(
        baseURL: URL,
        session: URLSession = .shared,
        tokenProvider: @escaping (String) -> String? = { _ in nil }
    ) {
        self.baseURL = baseURL
        self.session = session
        self.tokenProvider = tokenProvider
    }

    // MARK: Endpoints

    public func accounts() async throws -> [Account] {
        try await get("/api/accounts")
    }

    public func portfolio(_ name: String) async throws -> PortfolioDetail {
        try await get("/api/portfolios/\(name)")
    }

    public func orders(portfolio: String) async throws -> [PendingOrder] {
        try await get("/api/orders", query: ["portfolio": portfolio])
    }

    /// `from`/`to` are `YYYY-MM-DD` in the reporting timezone `tz` (IANA
    /// name); omit `from` for the whole life of the portfolio.
    public func performance(
        portfolio: String, from: String? = nil, to: String? = nil, tz: String? = nil
    ) async throws -> PerformanceReport {
        var q = ["portfolio": portfolio]
        if let from { q["date_from"] = from }
        if let to { q["date_to"] = to }
        if let tz { q["tz"] = tz }
        return try await get("/api/performance", query: q)
    }

    public func market() async throws -> MarketStatus {
        try await get("/api/market")
    }

    /// Per-account feed. Human accounts with an issued token require it;
    /// AI journals are open to read.
    public func journal(account: String, limit: Int = 50) async throws -> [JournalItem] {
        try await get("/api/journal", query: ["account": account, "limit": String(limit)], account: account)
    }

    public func agentsJournal(limit: Int = 50) async throws -> AgentsJournal {
        try await get("/api/journal/agents", query: ["limit": String(limit)])
    }

    // MARK: Transport

    func get<T: Decodable>(
        _ path: String, query: [String: String] = [:], account: String? = nil
    ) async throws -> T {
        let url = Self.url(base: baseURL, path: path, query: query)
        var req = URLRequest(url: url)
        req.timeoutInterval = 20
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let account, let token = tokenProvider(account), !token.isEmpty {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: req)
        } catch {
            throw APIError(status: 0, detail: "Can't reach \(baseURL.host ?? "server"): \(error.localizedDescription)")
        }
        guard let http = response as? HTTPURLResponse else {
            throw APIError(status: 0, detail: "No HTTP response from \(url.absoluteString)")
        }
        guard (200..<300).contains(http.statusCode) else {
            throw APIError(status: http.statusCode, detail: Self.detail(from: data) ?? "HTTP \(http.statusCode)")
        }
        do {
            return try Self.decoder.decode(T.self, from: data)
        } catch {
            throw APIError(status: http.statusCode, detail: "Unexpected response for \(path): \(error.localizedDescription)")
        }
    }

    static func url(base: URL, path: String, query: [String: String]) -> URL {
        var url = base
        for part in path.split(separator: "/") where !part.isEmpty {
            url.append(path: String(part))
        }
        guard !query.isEmpty, var comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return url
        }
        comps.queryItems = query.keys.sorted().map { URLQueryItem(name: $0, value: query[$0]) }
        return comps.url ?? url
    }

    /// FastAPI error bodies: `{"detail": "message"}`. Validation errors carry
    /// a list instead; those fall through to the HTTP status text.
    static func detail(from data: Data) -> String? {
        struct Body: Decodable { let detail: String }
        return try? JSONDecoder().decode(Body.self, from: data).detail
    }
}
