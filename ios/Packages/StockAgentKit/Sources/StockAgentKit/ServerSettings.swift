import Foundation
import Combine

/// Server URL and reporting timezone (UserDefaults) plus the token store.
/// The server is the source of truth for everything else.
@MainActor
public final class ServerSettings: ObservableObject {
    enum Keys {
        static let url = "stockagent.serverURL"
        static let timezone = "stockagent.timezone"
    }

    @Published public var serverURLString: String {
        didSet { defaults.set(serverURLString, forKey: Keys.url) }
    }

    /// IANA identifier; empty means "use the device timezone". Controls the
    /// performance window day boundaries, the same way `STOCK_AGENT_TZ` and
    /// the browser picker do for the web dashboard.
    @Published public var timezoneID: String {
        didSet { defaults.set(timezoneID, forKey: Keys.timezone) }
    }

    public let tokens: TokenStoring
    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard, tokens: TokenStoring = KeychainTokenStore()) {
        self.defaults = defaults
        self.tokens = tokens
        self.serverURLString = defaults.string(forKey: Keys.url) ?? ""
        self.timezoneID = defaults.string(forKey: Keys.timezone) ?? ""
    }

    public var baseURL: URL? { Self.parseURL(serverURLString) }

    public var timeZone: TimeZone {
        TimeZone(identifier: timezoneID) ?? .current
    }

    public func makeClient() -> APIClient? {
        guard let baseURL else { return nil }
        let store = tokens
        return APIClient(baseURL: baseURL, tokenProvider: { store.token(for: $0) })
    }

    /// Accepts "192.168.1.20:8642", "http://host:8642/", etc. Defaults the
    /// scheme to http (a local server) and drops any path.
    nonisolated public static func parseURL(_ raw: String) -> URL? {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !s.isEmpty else { return nil }
        if !s.contains("://") { s = "http://" + s }
        guard var comps = URLComponents(string: s), let host = comps.host, !host.isEmpty else {
            return nil
        }
        comps.path = ""
        comps.query = nil
        comps.fragment = nil
        return comps.url
    }
}
