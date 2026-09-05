import Foundation

/// Parsing and display helpers shared by the views and the models.
public enum Fmt {
    private static let isoFractional: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    private static let isoPlain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    /// Python `isoformat()` output, with or without microseconds.
    public static func timestamp(_ s: String) -> Date? {
        isoFractional.date(from: s) ?? isoPlain.date(from: s)
    }

    private static func dayFormatter(_ tz: TimeZone) -> DateFormatter {
        let f = DateFormatter()
        f.calendar = Calendar(identifier: .gregorian)
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = tz
        f.dateFormat = "yyyy-MM-dd"
        return f
    }

    /// A `YYYY-MM-DD` calendar day as local midnight (for chart axes).
    public static func day(_ s: String, tz: TimeZone = .current) -> Date? {
        dayFormatter(tz).date(from: s)
    }

    /// The `YYYY-MM-DD` the server expects for `date_from` / `date_to`.
    public static func dayString(_ d: Date, tz: TimeZone) -> String {
        dayFormatter(tz).string(from: d)
    }

    private static let currency: NumberFormatter = {
        let f = NumberFormatter()
        f.numberStyle = .currency
        f.locale = Locale(identifier: "en_US")  // amounts are always USD; keep "$" stable across device locales
        f.currencyCode = "USD"
        f.maximumFractionDigits = 2
        f.minimumFractionDigits = 2
        return f
    }()

    private static let plain: NumberFormatter = {
        let f = NumberFormatter()
        f.numberStyle = .decimal
        f.maximumFractionDigits = 4
        return f
    }()

    public static let missing = "—"

    public static func money(_ v: Double?) -> String {
        guard let v, v.isFinite else { return missing }
        return currency.string(from: NSNumber(value: v)) ?? String(format: "%.2f", v)
    }

    /// "+$1,234.50" / "−$12.00".
    public static func signedMoney(_ v: Double?) -> String {
        guard let v, v.isFinite else { return missing }
        let body = money(abs(v))
        return v < 0 ? "−" + body : "+" + body
    }

    /// Short axis labels: "$12.3k", "$1.2M".
    public static func compactMoney(_ v: Double) -> String {
        let a = abs(v)
        let sign = v < 0 ? "−" : ""
        switch a {
        case 1_000_000...: return String(format: "%@$%.1fM", sign, a / 1_000_000)
        case 10_000...: return String(format: "%@$%.1fk", sign, a / 1_000)
        default: return sign + money(a)
        }
    }

    /// "+3.2%" / "−0.8%".
    public static func pct(_ v: Double?, digits: Int = 2) -> String {
        guard let v, v.isFinite else { return missing }
        let body = String(format: "%.\(digits)f%%", abs(v))
        return v < 0 ? "−" + body : "+" + body
    }

    /// Unsigned, for volatility-style stats.
    public static func plainPct(_ v: Double?, digits: Int = 2) -> String {
        guard let v, v.isFinite else { return missing }
        return String(format: "%.\(digits)f%%", v)
    }

    public static func number(_ v: Double?, digits: Int = 2) -> String {
        guard let v, v.isFinite else { return missing }
        return String(format: "%.\(digits)f", v)
    }

    /// Share quantities without trailing zeros: 10, 2.5, 0.125.
    public static func qty(_ v: Double) -> String {
        plain.string(from: NSNumber(value: v)) ?? String(v)
    }

    private static let relativeFormatter: RelativeDateTimeFormatter = {
        let f = RelativeDateTimeFormatter()
        f.unitsStyle = .abbreviated
        return f
    }()

    public static func relative(_ d: Date?, now: Date = Date()) -> String {
        guard let d else { return missing }
        return relativeFormatter.localizedString(for: d, relativeTo: now)
    }

    public static func dateTime(_ d: Date?, tz: TimeZone = .current) -> String {
        guard let d else { return missing }
        let f = DateFormatter()
        f.timeZone = tz
        f.dateStyle = .medium
        f.timeStyle = .short
        return f.string(from: d)
    }
}
