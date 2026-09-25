// swift-tools-version:5.9
import PackageDescription

// Everything except the app shell lives here so it can be built and tested on
// macOS with plain `swift test` (no Xcode needed), and shared by the iOS app.
let package = Package(
    name: "StockAgentKit",
    platforms: [.iOS(.v17), .macOS(.v14)],
    products: [
        .library(name: "StockAgentKit", targets: ["StockAgentKit"]),
    ],
    targets: [
        .target(name: "StockAgentKit"),
        .testTarget(name: "StockAgentKitTests", dependencies: ["StockAgentKit"]),
    ]
)
