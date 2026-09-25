import Foundation
import Security

/// Where per-account API tokens live. The web dashboard keeps them in
/// localStorage; on iOS they belong in the Keychain.
public protocol TokenStoring: AnyObject {
    func token(for account: String) -> String?
    /// nil or empty removes the stored token.
    func set(_ token: String?, for account: String)
}

public final class KeychainTokenStore: TokenStoring {
    private let service: String

    public init(service: String = "stock-agent.api-token") {
        self.service = service
    }

    private func baseQuery(_ account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    public func token(for account: String) -> String? {
        var q = baseQuery(account)
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data
        else { return nil }
        return String(data: data, encoding: .utf8)
    }

    public func set(_ token: String?, for account: String) {
        SecItemDelete(baseQuery(account) as CFDictionary)
        guard let token, !token.isEmpty else { return }
        var add = baseQuery(account)
        add[kSecValueData as String] = Data(token.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
}

/// For tests and previews.
public final class InMemoryTokenStore: TokenStoring {
    private var tokens: [String: String] = [:]
    public init() {}
    public func token(for account: String) -> String? { tokens[account] }
    public func set(_ token: String?, for account: String) {
        if let token, !token.isEmpty { tokens[account] = token } else { tokens[account] = nil }
    }
}
