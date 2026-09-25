# stock-agent for iOS

A native SwiftUI client for the stock-agent server: accounts and portfolios,
live-valued positions, the windowed performance chart with risk stats, pending
orders, and the journals (per account and the all-agents feed). Read-only in
this first cut — trading still happens in the web dashboard or the CLI.

The app is a thin client. All state lives in the server's trade ledger, so the
phone needs to reach a running `./start.sh` server.

## Layout

```
ios/
  StockAgent.xcodeproj/        app shell (one target, no assets, no storyboard)
  StockAgent/                  StockAgentApp.swift + Info.plist
  Packages/StockAgentKit/      everything else: models, API client, views, tests
```

`StockAgentKit` is a Swift package that also builds on macOS, so the models
and client logic can be tested without Xcode:

```bash
cd ios/Packages/StockAgentKit && swift test
```

## Running it

1. Open `ios/StockAgent.xcodeproj` in Xcode 15 or newer.
2. Select the `StockAgent` target, set your Team under Signing & Capabilities,
   and change the bundle identifier if you like.
3. Run on a simulator or device (iOS 17+).
4. On first launch, enter the server address. On the same Wi-Fi as your Mac
   that is its LAN address on port 8642, e.g. `192.168.1.20:8642`. The
   simulator can use `localhost:8642` directly.

For access away from home, put the Mac and the phone on a VPN such as
Tailscale and use the Mac's VPN address, or host the server somewhere with
the SQLite file on persistent storage.

`Info.plist` sets `NSAllowsArbitraryLoads` because the server speaks plain
http on a private network. Tighten that if you front it with https.

## Tokens

Accounts have no passwords. If you issued a token for an account with
`stock-agent token issue <account>`, its journal is private and the app needs
that token: Settings › Account tokens. Tokens are stored in the Keychain.
Portfolio reads and AI journals stay open, so most screens work with no token.

## What talks to what

| Screen | Endpoint |
|---|---|
| Portfolios tab | `GET /api/accounts`, `GET /api/market` |
| Portfolio detail | `GET /api/portfolios/{name}`, `GET /api/orders`, `GET /api/performance` |
| Live prices | `/ws/prices` (ticks older than 2 minutes are dropped, same rule as the web dashboard) |
| Account journal | `GET /api/journal?account=` (token if issued) |
| Agents tab | `GET /api/journal/agents` |

Detail screens poll every 15 seconds and apply WebSocket ticks in between.
