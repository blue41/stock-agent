import Foundation
import Combine

/// Client for `/ws/prices`. Sends `{"subscribe": [tickers]}` and forwards
/// fresh ticks to `onTick`; stale ones (older than `Tick.maxAge`) are dropped
/// so a remembered price can never overwrite a fresher REST value.
@MainActor
public final class PriceStream: ObservableObject {
    @Published public private(set) var connected = false
    public var onTick: ((Tick) -> Void)?

    private var task: URLSessionWebSocketTask?
    private var subscribed: [String] = []
    private var baseURL: URL?
    private var wantConnected = false
    private var generation = 0

    public init() {}

    public func connect(baseURL: URL, tickers: [String]) {
        self.baseURL = baseURL
        subscribed = tickers
        wantConnected = true
        open()
    }

    /// Replace the subscription (the server treats each message as the
    /// full list).
    public func subscribe(_ tickers: [String]) {
        guard tickers != subscribed else { return }
        subscribed = tickers
        sendSubscribe()
    }

    public func disconnect() {
        wantConnected = false
        generation += 1
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        connected = false
    }

    nonisolated static func socketURL(_ base: URL) -> URL? {
        guard var comps = URLComponents(url: base, resolvingAgainstBaseURL: false) else { return nil }
        comps.scheme = comps.scheme == "https" ? "wss" : "ws"
        comps.path = "/ws/prices"
        comps.query = nil
        return comps.url
    }

    private func open() {
        guard wantConnected, let baseURL, let url = Self.socketURL(baseURL) else { return }
        generation += 1
        let gen = generation
        let t = URLSession.shared.webSocketTask(with: url)
        task = t
        t.resume()
        connected = true
        sendSubscribe()
        Task { await receiveLoop(t, generation: gen) }
    }

    private func sendSubscribe() {
        guard let task, !subscribed.isEmpty,
              let data = try? JSONSerialization.data(withJSONObject: ["subscribe": subscribed]),
              let text = String(data: data, encoding: .utf8)
        else { return }
        task.send(.string(text)) { _ in }
    }

    private func receiveLoop(_ t: URLSessionWebSocketTask, generation gen: Int) async {
        while wantConnected, gen == generation {
            do {
                let message = try await t.receive()
                guard let data = Self.payload(message),
                      let tick = try? APIClient.decoder.decode(Tick.self, from: data),
                      tick.isFresh()
                else { continue }
                onTick?(tick)
            } catch {
                connected = false
                guard wantConnected, gen == generation else { return }
                try? await Task.sleep(for: .seconds(5))
                if wantConnected, gen == generation { open() }
                return
            }
        }
    }

    private static func payload(_ message: URLSessionWebSocketTask.Message) -> Data? {
        switch message {
        case .data(let d): return d
        case .string(let s): return s.data(using: .utf8)
        @unknown default: return nil
        }
    }
}
