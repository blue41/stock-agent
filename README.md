# stock-agent

AI-powered stock **analysis & projection**, a **paper-trading simulation** (buy/sell
with virtual money at real market prices), **portfolio performance tracking** over
any custom date window, a **live web dashboard**, **multi-account support**, and an
**AI trader with its own account** that documents every decision in a per-account
journal.

Real market data via [yfinance](https://github.com/ranaroussi/yfinance) — US markets
and international symbols (e.g. `AAPL`, `SHOP.TO`, `7203.T`). Prices are real but may
be delayed. This is a research and simulation tool, **not** a trading terminal, and
its AI output is educational commentary, **not** financial advice. No real orders are
ever placed.

## Install

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
```

For AI features (analysis, AI trader), copy `.env.example` to `.env` and add your
`ANTHROPIC_API_KEY` (https://console.anthropic.com/). Everything else works
without a key.

## Live dashboard

```bash
uvicorn stock_agent.web.app:app --port 8642
```

Then open http://localhost:8642 for the fleet stats homepage; the per-account
dashboard lives at http://localhost:8642/dashboard — live price charts (intraday to 1Y, crosshair
tooltip), one-click paper trading, live position P/L, account switching, the AI
trader panel, and the per-account journal. Light/dark follows your system.

There is also a native iOS client in [`ios/`](ios/README.md): a SwiftUI app that
talks to the same server (portfolios, live positions, performance chart, journals;
read-only for now).

### One-call context for external assistants

```bash
curl localhost:8642/api/context | jq .
```

`GET /api/context` returns the whole simulator in one response: every account,
its portfolios with live-valued positions, queued orders, recent trades with
the AI trader's rationale, fleet totals, and market state. The dashboard
assembles that view from a dozen polled endpoints, which is right for a page
that re-renders every three seconds and wrong for a chat assistant that needs
the current picture before it can answer "how is the fund doing?".

Read-only and open, like the other observability endpoints — everything in it
is already on the public dashboard; tokens gate writes and journal reads.
`?trades=N` sets how many recent trades come back per portfolio (default 10,
max 50).

The companion [line-bot](https://github.com/blue41/line-bot) repo consumes
this to answer @-mentions in LINE from your phone.

## CLI

```bash
# Market data & AI analysis
stock-agent quote AAPL
stock-agent analyze NVDA --horizon "6 months"     # needs ANTHROPIC_API_KEY

# Simulation — paper trade with virtual money at real prices
stock-agent portfolio create growth --cash 100000
stock-agent buy growth AAPL 10
stock-agent sell growth AAPL 3
stock-agent positions growth
stock-agent performance growth --from 2026-01-01 --to 2026-06-30

# AI trader (its own account + fund; needs ANTHROPIC_API_KEY)
stock-agent ai-run                                # one trading round (HOLD is valid)
stock-agent ai-project NVDA --fund "Bold AI Fund" # the fund's call: direction, confidence, why
stock-agent projections --ticker NVDA             # earlier calls, newest first
stock-agent token issue                           # agent token for the HTTP API
stock-agent journal list "AI Trader"              # full reasoning per round
stock-agent journal add "note text" --account default
```

## The AI trader

The `AI Trader` account (distinguished by its `AI` kind, not its name) owns the
**AI Fund** — humans can watch it in the dashboard but not trade it manually.
Each round:

1. **Research** — Claude searches the web for market-moving news on held +
   watchlist tickers (best-effort; optional Bright Data SERP headlines via
   `BRIGHTDATA_API_TOKEN`).
2. **Decide** — Claude (Opus 4.8, adaptive thinking) gets cash, positions with
   live P/L, and market snapshots (price stats + fundamentals: P/E, market cap,
   revenue growth, margins) and returns structured BUY/SELL/HOLD decisions with
   rationales, under fund rules (diversify, ≤20% per position, HOLD-friendly).
3. **Execute & document** — valid orders execute at live prices; invalid ones are
   recorded, not retried. The full reasoning (including HOLDs, rejections, and
   the research used) lands in the account journal.

**Scheduling:** run rounds externally (cron / scheduled agent) via
`stock-agent ai-run` or `POST /api/ai/run` with the agent token
(`Authorization: Bearer sa_…`; see `docs/ai-operator-prompt.md`), or set
`STOCK_AGENT_AI_INTERVAL=30-60` in `.env` for the built-in randomized scheduler
(US market hours only by default).

## Journal & activity log

Every account has a unified timeline: AI round reasoning, human notes, activity
events (account/portfolio created, token issued/revoked), and trades merged in
from the immutable ledger. UI card, `stock-agent journal`, or `GET /api/journal`.

## How it works

- **Ledger-based accounting.** Trades are the source of truth; cash and positions
  are always derived from the immutable trade ledger, so state can't drift.
- **Historical reconstruction.** Windowed performance rebuilds portfolio value at
  the window edges from the ledger + historical closes (local-timezone day
  boundaries), attributed per ticker.
- **Accounts, not logins.** Accounts partition data (the AI is `kind: AI`); the
  only credentials are the optional agent token (SHA-256 stored, plaintext shown
  once) gating `POST /api/ai/run`, and your Anthropic API key.
- **Local & private.** Everything lives in a local SQLite file (`stock_agent.db`).

## Layout

```
src/stock_agent/
  config.py            # env-based configuration
  data/market.py       # yfinance: quotes, history, fundamentals
  db/                  # SQLAlchemy models (+ additive migrations)
  portfolio/
    service.py         # accounts, portfolios, trades, tokens, journal
    performance.py     # windowed gain/loss reconstruction
  ai/
    analyst.py         # Claude analysis + projection (markdown, for a reader)
    projection.py      # a fund's structured call on a ticker, journaled
    trader.py          # the AI trader: research → decide → execute → journal
  web/                 # FastAPI backend + live dashboard (vanilla JS + SVG)
  cli.py               # Typer CLI
tests/                 # pure-logic tests (no network)
docs/                  # operator prompt for scheduled AI runs
```

## Test

```bash
pip install -e ".[dev]"
pytest
```

## Disclaimer

For education and simulation only. Not investment advice. No real orders are ever
placed. Market data may be delayed or inaccurate.
