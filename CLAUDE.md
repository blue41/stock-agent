# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A paper-trading simulator on real market data: multi-account portfolios, a live
web dashboard, windowed performance attribution, an AI trader with its own
account, and a per-account journal. Virtual money only — nothing here places
real orders, and AI output is educational, not advice.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"   # setup
.venv/bin/pytest                                             # all tests
.venv/bin/pytest tests/test_portfolio.py::test_name          # one test
./start.sh                                                   # stats home → http://localhost:8642 · dashboard → /dashboard
.venv/bin/stock-agent --help                                 # CLI (Typer)
```

- The server does not hot-reload Python: **restart it after backend changes**
  (`lsof -nP -iTCP:8642 -sTCP:LISTEN -t | xargs kill`, then `./start.sh`).
  The dashboard HTML is read from disk per request, so frontend-only edits
  need just a browser reload.
- Tests are pure logic with **no network**: anything touching market data must
  monkeypatch (`get_quote`, `get_history`, `close_price_on_or_before`) or pass
  explicit prices/`market_open=` flags. Keep it that way.
- `stock_agent.db` at the repo root is the user's **live simulation state**
  (real accumulated trading history). Never reset it; point destructive
  experiments at a scratch DB via `STOCK_AGENT_DB=/tmp/... `.

## Architecture

Layering (each layer only calls downward):

```
web/app.py (FastAPI + background loops)   cli.py (Typer)
        └────────────┬────────────────────────┘
             portfolio/service.py  (accounts, ledger, orders, journal, tokens)
             portfolio/performance.py  (windowed reconstruction)
             ai/  (analyst, trader, summarizer, projection — Claude via config.model)
             data/  (market.py: yfinance/Finnhub quotes · stream.py: PriceHub)
             db/  (SQLAlchemy models + additive migrations)
```

### Load-bearing invariants

- **The trade ledger is the only source of truth.** Cash and positions are
  *derived* by replaying `portfolio.trades` (`service.cash_balance`,
  `service.positions`, both accept `until=` for point-in-time). Never store a
  balance or quantity column — historical reconstruction in `performance.py`
  depends on replay.
- **Migrations are additive only**: `db/session.py:_migrate()` checks
  `PRAGMA table_info` and issues `ALTER TABLE ADD COLUMN`. New columns must be
  nullable or defaulted and added there — there is no Alembic.
- **Identify special accounts by `kind`, not name.** The AI account is
  `Account.kind == AccountKind.AI` (`service.get_ai_account`); names are
  user-renamable and `ensure_base_accounts()` matches by kind so renames don't
  recreate accounts. Exactly one account has `is_default`.
- **Two price paths, both freshness-guarded.** REST: `web.app.cached_quote`
  (short TTL, serves stale on upstream failure, never raises to the UI).
  Push: `data/stream.py` `PriceHub` (Yahoo websocket by default, Finnhub with
  `FINNHUB_API_KEY`) with a market-hours silence watchdog and a 2-minute
  freshness cap (`is_fresh`) on replay/render — a remembered tick is not a
  live price. Yahoo returns **NaN when rate-limiting**; `_as_float` maps
  non-finite to `None` — route any new price parsing through it or NaN
  silently poisons every downstream sum.
- **Market hours are always US Eastern** (`data.market.MARKET_TZ`,
  `is_us_market_open`), independent of the display timezone. The reporting
  timezone (`STOCK_AGENT_TZ` → `Config.tzinfo`, overridable per request via
  `tz=` and per browser in the UI) controls performance-window *day
  boundaries* — windows mean local calendar days, so an evening trade belongs
  to the user's day even past midnight UTC.
- **Orders route through `service.place_order`**: market open → immediate
  `execute_trade` at the live quote; closed → `PendingOrder` (soft checks at
  queue time, authoritative validation at fill). A 30s loop in `web/app.py`
  fills the queue at the open. CLI `buy`/`sell`, `POST /api/trade`, and the
  AI trader all use this path; only explicit-price trades bypass it.
- **The journal is the audit surface.** `journal_entries` holds notes,
  `ai_round` records, `projection` calls, and `activity` events (written
  best-effort by `service._log` on mutations); trades are **merged in at read
  time** by `service.timeline()`, never duplicated into the journal. Digests
  (`ai/summarizer.py`) are stored on the entry; a skip sentinel marks entries
  too short to summarize.
- **Projections are journal entries, not a table.** `ai/projection.py` asks
  Claude, from one AI fund's seat (its position, fill rationale and journal
  mentions of the ticker), for a structured call — direction, confidence,
  `horizon_sessions` (default 20, the scorecard's longest), expected band,
  thesis, drivers, risks, invalidation — and stores it with
  `kind="projection"`: the fields in `payload`, a readable rendering in
  `body`, `price_at` so it can be checked later. `POST /api/ai/project` is
  token-gated like `/api/ai/run`; `GET /api/ai/projections` is an open read
  that adds `move_pct`/`on_track` from the quote cache (a check-in, not a
  grade). New kinds must be added to `journals.html`'s `KIND_GROUP` or they
  show under no filter tab.
- **`/api/context` is the one-call view for outside agents** (the companion
  LINE bot uses it): accounts → portfolios → positions/orders/recent trades,
  plus fleet totals and market state. It shares `_portfolio_snapshot()` with
  `/api/portfolios/{name}`, so a change to how a portfolio is reported lands
  in both — keep it that way rather than growing a second shape. Open and
  read-only, like the other observability reads; nothing in it is absent from
  the public dashboard.

### Auth model (opt-in tokens, deliberate asymmetry)

Accounts have no passwords. An account with an issued token (SHA-256 stored,
plaintext shown once by `stock-agent token issue`) requires
`Authorization: Bearer sa_…` for: its journal reads+writes (human accounts),
journal *writes* and `/api/ai/run` (AI account), and — any kind —
`POST /api/trade` / order cancellation on its portfolios. AI
journal/trade-log *reads* are intentionally open (observability). No token
issued → endpoints stay open for local use. The CLI bypasses HTTP auth
entirely (trusted local DB access).

### AI integration rules

- The trader's research call uses `config.ai_research_model`; its fixed system
  prompts carry `cache_control`; each round's tokens and estimated USD are on
  the journal entry (`payload.usage`, `ai/usage.py`, `stock-agent ai-usage`).
  The auto-trade loop (only) skips idle rounds (`trader._idle_check`).
- All other Claude calls use `config.model` (default `claude-sonnet-5`), streaming
  with `stream.get_final_message()`, adaptive thinking, and structured outputs
  (`output_config` json_schema) where a machine-readable result is needed
  (trader decisions, journal digests).
- **Every AI feature must degrade gracefully without `ANTHROPIC_API_KEY`**:
  raise `AIUnavailableError` → CLI prints and exits 1, HTTP returns 400 with
  the same message. Web research in the trader is best-effort (failure ⇒
  round proceeds without news).
- The AI account is normally driven by an **external scheduler** hitting
  `POST /api/ai/run` or `stock-agent ai-run` (operator prompt in
  `docs/ai-operator-prompt.md`); the built-in dashboard panel is hidden unless
  `STOCK_AGENT_AI_PANEL=1`, and the built-in auto-trade loop runs only when
  `STOCK_AGENT_AI_INTERVAL` is set. Trader guardrails live in the system
  prompt *and* in `execute_trade` validation — the model proposes, the ledger
  disposes.

### Frontend

Four pages under `web/static/`: `stats.html` (homepage, `/`), `index.html`
(the per-account dashboard, `/dashboard`; `/stats` 308-redirects to `/`),
`positions.html` (`/positions`: every agent's positions in one sortable table,
built from a single `/api/context` poll), and `journals.html` (`/journals`). Each header's `stock-agent` brand links back to
`/`. Vanilla JS + hand-drawn SVG charts, no build step, served with
`Cache-Control: no-cache`. Conventions: all dynamic
strings (account names, model output) go through `textContent`, never
innerHTML; both charts render via the shared `renderLineChart` (crosshair
tooltip included); `state.detail` is updated by 3s REST polling *and* WS ticks
(`onTick` drops ticks older than 2 minutes so stale pushes can't overwrite
fresher REST data); per-account tokens live in `localStorage.acctTokens`.

### iOS client

`ios/` holds a SwiftUI app (`StockAgent.xcodeproj`) whose logic lives in the
`ios/Packages/StockAgentKit` package so it builds and tests on macOS with
`swift test` (no Xcode needed). It is a read-only REST + WebSocket client of
the same API: Codable models mirror `web/app.py` payloads (snake_case → camelCase),
tokens go in the Keychain, and `PriceStream` applies the same 2-minute tick
freshness cap as the web dashboard. Keep it read-only unless trading is added
through `POST /api/trade` with the per-account token.

## Environment (.env, all optional)

`ANTHROPIC_API_KEY` (all AI features) · `STOCK_AGENT_MODEL` ·
`STOCK_AGENT_DB` · `STOCK_AGENT_TZ` · `STOCK_AGENT_AI_INTERVAL` (e.g. `30-60`,
built-in auto-trade) · `STOCK_AGENT_AI_FUND` (which AI fund that loop trades —
scorecard key, account name or portfolio name; unset = the default AI fund,
unresolvable = loop stays off) · `STOCK_AGENT_AI_MARKET_HOURS_ONLY` ·
`STOCK_AGENT_AI_RESEARCH_MODEL` (default `claude-sonnet-5`) ·
`STOCK_AGENT_AI_IDLE_SKIP_PCT` (default 2, 0 = never skip) ·
`STOCK_AGENT_AI_WATCHLIST` (comma list, replaces the trader's default
watchlist; an explicit run watchlist still wins) ·
`STOCK_AGENT_AI_BENCHMARK_SINCE` (YYYY-MM-DD; adds a return-vs-SPY and logged
AI-cost line for that window to the trader's scoreboard) ·
`STOCK_AGENT_AI_PANEL` · `FINNHUB_API_KEY` (real-time US quotes + stream) ·
`BRIGHTDATA_API_TOKEN`/`BRIGHTDATA_SERP_ZONE` (extra news source — unverified
against a live token).

`CLAUDE_CODE_OAUTH_TOKEN` / `STOCK_AGENT_USE_OAUTH_TOKEN` — alternate auth for
`ai/client.py:build_client`, using a Claude Code subscription OAuth token
(`claude setup-token`) instead of `ANTHROPIC_API_KEY`. Covers the analyst
(`ai/analyst.py`), journal summarizer (`ai/summarizer.py`) and projections
(`ai/projection.py`) only — the AI trader (`ai/trader.py`) always uses
`ANTHROPIC_API_KEY` directly, since its trade decisions are driven by an
external client. `ai/client.py:auth_mode()` names the path in use; stored AI
output (projection payloads) records it. **Off by default**
(`STOCK_AGENT_USE_OAUTH_TOKEN` must be `1`/`true`/`yes`). Consider whether your
Claude subscription terms permit programmatic use before enabling.

- **OAuth requires the Claude Code identity system block.** The Messages API
  only accepts an OAuth token when the *first* `system` block is exactly
  `"You are Claude Code, Anthropic's official CLI for Claude."`; without it the
  request fails with a spurious `429 rate_limit_error` (and no ratelimit
  headers). `ai/client.py:system_prompt()` prepends that block on the OAuth
  path and keeps the caller's real prompt as a second block — always build the
  `system=` value through it, never pass a bare string when OAuth may be on.
