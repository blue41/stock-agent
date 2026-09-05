import SwiftUI
import StockAgentKit

/// The app shell. Everything else lives in the StockAgentKit package so it can
/// be built and tested without Xcode.
@main
struct StockAgentApp: App {
    var body: some Scene {
        WindowGroup {
            RootView()
        }
    }
}
