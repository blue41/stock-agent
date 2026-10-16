# Agentic roadmap: features, architecture, implementation plan, risks

Status: proposal, last updated 2026-10-06. Built from the "New Frontier"
analysis of 3,095 Cowork fund runs (Jul 20 – Oct 2), a tool-usage count over
962 fund runs (Sep 22 – Oct 6), and a read of this codebase. Nothing here is
built yet.

## TL;DR

- **Goal:** better agent performance, meaning funds that notice, think and
  act when it matters. Cost is tracked but doesn't drive the design.
- **Problem:** the fund agents can only think at fixed 20-minute slots.
  Between rounds they are blind:
  - they can't react to a move at 10:07;
  - they can't schedule a follow-up ("check after the 2pm Fed release");
  - they can't continue a line of research;
  - their stops depend on a round happening to run and reading a markdown
    file correctly.

  Each round also spends ~115k tokens of context on unused connector tools
  instead of on the fund.
- **Approach:** keep the Cowork rounds running. The platform:
  - lets each fund think **whenever something relevant happens, or
    whenever it asked to be woken** (event rounds and agent-scheduled
    follow-ups);
  - gives those rounds better context and research tools;
  - fills stops and targets itself;
  - grades decisions so the funds learn.
- **This week, no code:** point LINE notifications at localhost, decide on
  AI Fund, confirm the OAuth path is on for the event worker, get provider
  API keys.
- **Build order:**
  1. Foundations: WAL mode, rounds table and an agent-performance page,
     stop/target/alert orders, risk limits, memory in the database.
  2. Research tools to replace the claude.ai connectors, the MCP server, and
     one prompt template.
  3. Event rounds alongside Cowork, including **agent-scheduled
     follow-ups**: agent profiles, a per-fund lock, event detection, a
     worker calling the Claude API, guardrails, dry run.
  4. Decision grading and learning, a shared brief, LINE approvals, a
     leaderboard.
  5. Widen event rounds from "the stock that woke me" to the whole fund,
     once the gates pass.
- **Main risks:** two agents acting differently on one fund; more rounds
  causing churn; self-scheduled wakes turning into a permanent extra
  schedule. These are covered by a narrow scope at first, a same-model
  pilot, a dry-run gate, caps and cooldowns against runaway loops, and
  approval for new positions when scope widens (Part 4).
- **Backup plan:** Cowork rounds keep running throughout, and every new
  piece is behind a flag that defaults to off, so turning it off returns to
  today's behaviour. If the in-platform worker underperforms, Plan B is
  headless `claude -p` and Plan C is a more frequent, wake-aware Cowork
  schedule (Part 5).
- **Expect total cost to go up,** not down: the 20-minute schedule stays,
  and event rounds and follow-ups are added on top. `/ops` shows by how
  much.
- **Decided (2026-10-09):** event rounds run as an **in-platform worker**
  calling the Claude API with **`CLAUDE_CODE_OAUTH_TOKEN`** (your Claude
  subscription), through the existing OAuth path in `ai/client.py`. Usage
  counts against the same subscription limits as Cowork and your
  interactive sessions.
- **Your calls:** provider keys and the Phase 0 choices.

**The idea in one line:** the platform holds state and decides *when* a fund
needs to think, including when the fund itself asked to be woken. The model
spends its context on the decision, not on unused tools. Today:
- a fund can think only at fixed 20-minute slots, and nothing between them
  can wake it;
- every round loads about 115k tokens of mostly unused tool definitions;
- price levels and memory live in markdown files;
- nothing records whether past decisions were right.

**How we get there without a big-bang switch:** keep the Cowork scheduled
rounds running as they are. Copy each fund's setup into the platform and let
the platform add three things:
- it fills stops and targets itself, with no model;
- it starts **event rounds** when something happens or when a fund asked
  to be woken;
- it records and grades decisions.

The Cowork schedule stays. Slowing it is optional, not a goal.

## Contents
- Corrections to the earlier outline
- Part 1: New features and what they bring
- Part 2: Architecture and what it brings
- Part 3: Implementation plan (Phases 0–5)
- Part 4: Risks and controls
- Part 5: Backup and back-out plan (switches, failure fallbacks, ordered back-out steps per phase, verification)
- Sequence, dependencies, open decisions

---

## Corrections to the earlier outline (verified 2026-10-04)

1. **Connectors cannot be removed per task.**
   - Cowork's task store
     (`local-agent-mode-sessions/<acct>/<org>/scheduled-tasks.json`) has no
     connector field. A task record's keys are `approvedPermissions`,
     `cronExpression`, `enabled`, `model`, `permissionMode`,
     `userSelected*` and bookkeeping.
   - The only switch is
     `~/Library/Application Support/Claude/mcp-user-tool-toggles.json`,
     which applies to **all** your sessions, interactive ones included.
2. **Current models per task:** `ai-trading` = Opus 5.5,
   `ai-trading-bold` = Opus 5.5, `ai-trading-cruise` = Sonnet 5.5,
   `ai-trading-rocket` = **Fable 5.1**, `ai-trading-steady` = disabled.
   - All enabled tasks run `*/20 9-16 * * 1-5`.
   - Model and cron can only be changed by editing that file **while
     Claude.app is quit**.
3. **The fund prompts still contain tokens.** `round_context.py` already
   reads `ops/fund_tokens.json`, but in the newest run of each fund the `sa_`
   token sits inside `initialMessage`, which is the task prompt itself.

---

## Part 1: New features and what they bring

### F1. A stock-agent MCP server
One set of tools (`get_context`, `get_quote`, `place_order`, `set_level`,
`journal`, `history`) shared by Cowork tasks, the LINE bot, cloud sessions,
event rounds and the built-in trader.
- **Fewer failures:** rounds call typed tools instead of building shell
  strings. That removes most of the 6,100 osascript calls and their quoting
  failures, plus the ~115 badly formed connector calls.
- **Reuse:** every consumer gets the same abilities for free.
- **Less code:** about a dozen `ops/` scripts can be retired.

### F2. React when something happens (event rounds)
The platform starts a round for a fund when:
- a held stock moves sharply;
- earnings come up;
- an order fills;
- you nudge it on LINE;
- an alert level is reached;
- the fund itself asked to be woken (F8).

What it brings:
- **Reaction in seconds** instead of up to 20 minutes, on top of the
  schedule rather than instead of it.
- **Decisions made at the right moment,** with the trigger in front of the
  model.

### F8. Agents schedule their own follow-ups
A round can end by asking for its next look:
- "Wake me at 14:05, after the Fed decision."
- "Wake me if NVDA drops below $X or rises above $Y."
- "Wake me the morning after AAPL reports."
- "Check again in 30 minutes. I'm watching how the open settles."

What it brings:
- **Each fund sets its own rhythm,** instead of being fixed to 20-minute
  slots.
- **Investigations can continue:** a round can pick up where the last one
  left off, at the time that matters.

It is one tool, `request_wake(when | price_level | event)`, mapped onto
mechanisms that already exist in this plan:
- a timed wake is a `wake_requests` row with `fire_at`;
- a price wake is an ALERT order (1c);
- an event wake is a detector trigger (3c).

### F3. Stop and target prices on every buy (bracket orders)
Filled by the existing 30-second loop, with no model at the moment of the
fill. The model decides the level when it sets it; carrying it out is just a
price comparison.
- **On time:** stops fire between rounds, even with the desktop app closed.
- **No invented levels:** levels live in the database, so agents can't
  misremember or invent them.
- **Discipline enforced in code:** a model asked "should we sell?" at the
  stop can talk itself out of it. A stop can't.
- **Soft levels still get judgement:** they can be stored as **alerts**,
  which start an event round instead of selling.

### F4. Structured decision records plus nightly grading
Every trade or hold records its thesis, confidence, and what would prove it
wrong. Lessons become ranked database rows.
- **Learning from outcomes:** funds learn from what happened, not from how a
  day felt in a retro. Lessons that never pay off are dropped automatically.
- **Insight:** you can see which kinds of reasoning actually make money.

### F5. One shared morning analyst
The smart-money, IPO and earnings scans run once, and every fund reads the
result.
- **Cheaper briefs:** scans run once a day instead of four times, so the
  brief rounds' extra cost falls to about a quarter.
- **Fair comparison:** every fund works from the same facts, so differences
  in results come from strategy, not data luck.

### F6. You in the loop through LINE
Approve or veto large trades, nudge a fund, or ask "why did Bold hold?"
- **Control without the dashboard:** you steer from your phone.
- **Little new plumbing:** the bot already has `/send`, group chats and the
  scoped stock tool.

### F7. A leaderboard and risk metrics
Drawdown, Sharpe ratio, concentration, win rate, and P/L per token dollar,
across the funds.
- **Is each fund worth its cost?** For example, Bold is up 6.7% while Cruise
  is down 0.3%, on a tenth of the trades.
- **Evidence for budget decisions:** move money and model budget toward the
  strategies that work.

## Part 2: Architecture and what it brings

### A1. Who runs the rounds
There are three options:
- **Cowork only (today).** No new infrastructure, plus its run history and
  connectors. But every round pays the ~115k-token startup cost, and nothing
  outside the desktop app can start a round.
- **Cowork plus a platform event worker (chosen, 2026-10-09).**
  - Cowork keeps the brief, scheduled trading, wrap and retro.
  - A worker process in this codebase calls the Claude API directly from
    Python to run event rounds. It authenticates with
    `CLAUDE_CODE_OAUTH_TOKEN` through `ai/client.py:build_client` (the
    OAuth path the analyst and summarizer already use), not
    `ANTHROPIC_API_KEY`.
  - The worker sends only the context and tools it chooses, so there's no
    connector startup cost.
- **Full headless runner (later, if the data supports it).** The same worker
  takes over the scheduled rounds too, and Cowork tasks are retired one fund
  at a time.

### A2. Move fund state into the platform
Levels, lessons, memory, per-fund risk limits, and each fund's agent profile
(prompt, model, schedule, settings).
- **Fewer memory failures:** ends about 250 failed memory reads, 104 "file
  too large" errors and 67 searches of your home folder.
- **Smaller context:** AI Fund stops loading a 121KB file (roughly 30k
  tokens) every round.
- **Guarantees, not instructions:** risk limits are enforced by the ledger,
  not left for the model to remember.

### A3. A rounds table and an agent-performance page
Every round reports its trigger, decision, outcome, duration, tokens and
cost.
- **Performance first:** the page leads with how well the agents work, not
  what they cost:
  - reaction latency (trigger → decision);
  - stops filled on time versus missed;
  - decisions graded right (4a);
  - win rate and P/L per decision.

  Cost is a column, not the headline.
- **Watchdog:** a LINE alert when a fund stops running.
- **Measurement:** shows whether every other change here actually improved
  the agents.

### A4. Platform research tools instead of claude.ai connectors
The connector logins can't be reused outside Claude, so the platform wraps
the dozen endpoints the funds actually use.
- **Shared and cached:** one fetch serves every fund.
- **Typed and testable:** no badly formed calls, and tests use stubs instead
  of the network.
- **Visible:** every call shows on `/ops`.

### A5. Notifications to the LINE bot over localhost instead of ngrok
- **Removes a known failure:** the Chinese channel goes dark whenever the
  ngrok address changes.

### A6. API tokens out of the prompts
- **One place to rotate:** today each fund's token ends up in every saved
  run record.

### A7. Generate the prompts from one template
- **One edit, not five:** a rule change is made once. The Oct 3 pause rule
  had to be pasted into every prompt.
- **No drift:** `verify_prompt_parity.py` can be retired.
- **Easy expansion:** a sixth fund becomes a config entry.

---

## Part 3: Implementation plan

### Ground rules for every item (from CLAUDE.md)
- **The ledger is the only source of truth.** Orders, levels, limits,
  profiles, locks and wake requests are fine; balance or quantity columns are
  not.
- **Migrations are additive only:** nullable or defaulted columns in
  `db/session.py:_migrate()`; new tables come from `create_all`.
- **Special accounts are identified by `kind`**, never by name.
- **Tests make no network calls.** Prices come from an injected
  `price_lookup` or explicit values. Provider and Claude calls sit behind
  functions the tests monkeypatch.
- **Experiments run on `STOCK_AGENT_DB=/tmp/...`, never `stock_agent.db`.**
  Restart the server after backend changes.
- **One reporting shape:** portfolio reporting changes go through
  `_portfolio_snapshot()`, so `/api/context` and `/api/portfolios/{name}`
  stay the same.
- **Open reads, token-gated writes.**
- **Update CLAUDE.md when 1g lands:** it currently says only the analyst
  and summarizer use the OAuth token, and the trader always uses
  `ANTHROPIC_API_KEY`. After 1g, the trader path and the event worker use
  `CLAUDE_CODE_OAUTH_TOKEN` by default, switchable with
  `STOCK_AGENT_TRADER_AUTH`. Say explicitly that this reverses the current
  "OAuth off by default" convention for those paths only.
- **Every phase starts with a written exit criterion and rollback note.**
  Feature flags default to off.

### Phase 0: no code, done by hand (this week)

| Change | How | Payoff |
|---|---|---|
| *Optional:* Rocket's model | Only if you want to: quit Claude.app, edit `model` for `ai-trading-rocket` in `scheduled-tasks.json`. Fable 5.1 costs about $45/day more than Opus 5.5. Whether it trades better is for the leaderboard (4d) to answer | Your call |
| Point notifications at localhost | In `ops/notify_config.json`, set `webhook_zh.url` to `http://127.0.0.1:3000/send`, then run `python3 ops/notify.py --selftest` | Ends the ngrok-rotation outages for outgoing messages |
| Decide on AI Fund | Retire it (`enabled: false`, same quit-the-app edit), or run `ops/condense_memory.py` and keep it | About $34/day if retired |
| Confirm Steady is meant to be off | Nothing to do if it is | — |
| Confirm the OAuth path | `CLAUDE_CODE_OAUTH_TOKEN` is already in `.env`. The trader path and event worker select it with `STOCK_AGENT_TRADER_AUTH` (1g, default `oauth`); `STOCK_AGENT_USE_OAUTH_TOKEN` only gates the analyst and summarizer. Refresh the token with `claude setup-token` if it has expired. CLAUDE.md flags checking that your subscription terms permit this programmatic use: your call | The event worker can authenticate |
| Get provider API keys | Massive, Alpha Vantage, Bright Data dashboards → `.env` | Unblocks the research tools |
| Connectors (optional) | Only if you accept turning them off **everywhere**: AllTrails, Thumbtack, Figma, travel, finance, OilPriceAPI | Smaller Cowork startup cost, at the cost of interactive sessions |

The notify change needs no code: the ngrok resync only fires on
`ERR_NGROK_3200`, which can't happen on localhost, and the send path has no
https requirement.

### Phase 1: platform foundations

One branch and one PR per item, in this order.

#### 1a. SQLite WAL mode
- **Change:** `init_engine` sets `PRAGMA journal_mode=WAL`; transactions
  stay short.
- **Why:** the live DB runs in `delete` journal mode today, so a second
  writer process (the event worker) would hit "database locked" errors.
- **Tests:** a concurrent-writer test on a scratch DB.

#### 1b. Rounds table and agent-performance page (A3). Built early so every later step can be measured.
- **Schema:** table `rounds`:
  - `id`, `account_id`, `holder` (`cowork|event`), `round_type`
    (`brief|trade|wrap|retro|event|other`)
  - `started_at`, `ended_at`, `model`, `outcome`
    (`traded|held|skipped|error`), `trades`
  - the four token fields (`input`, `cache_creation`, `cache_read`,
    `output`), `cost_usd`, `wake_id`, `note`
- **API:**
  - `POST /api/rounds`: token-gated.
  - `GET /api/rounds?fund=&since=`: open.
  - A `rounds_today` summary per fund in `/api/context`.
- **Backfill:** `ops/round_cost_report.py --emit-json` posts history.
- **Watchdog:** a nullable `accounts.watchdog_minutes` (NULL means "not
  expected to run"). A watched fund with no round for that long during
  market hours gets one deduplicated LINE and email alert per gap.
- **Extra columns for performance:** `trigger` (schedule, event reason or
  self-wake) and `triggered_at`, so reaction latency = decision time −
  trigger time.
- **Frontend:** `/ops`, leading with agent performance:
  - reaction latency per fund (the schedule's worst case is 20 minutes);
  - stops filled on time versus missed;
  - outcome mix (traded, held, skipped);
  - missed rounds.

  Graded decisions and win rate are added when 4a and 4d land. Cost per fund
  and per trade sit in a secondary column. Uses `renderLineChart` and
  `textContent` only.
- **Acceptance:** `/ops` matches `round_cost_report.py` for a day.

#### 1c. Bracket, stop, limit and alert orders (F3)
- **Schema:** nullable columns on `pending_orders`:
  - `order_type` (`MARKET|LIMIT|STOP|ALERT`; NULL means MARKET)
  - `limit_price`, `stop_price`, `parent_order_id`, `oco_group`,
    `expires_at`
  - Pick one way to mark "armed" (an `ARMED` status, or QUEUED with a
    trigger) and document it.
- **Service:**
  - `place_order(..., stop_price=, target_price=, order_type=,
    limit_price=)`.
  - A filled BUY with a stop or target creates linked SELL children sharing
    an `oco_group`.
- **Fill loop (critical):** `process_pending_orders` currently fills
  **every** queued order at the open. Change it so that:
  - MARKET orders behave as today.
  - STOP, LIMIT and target orders fill only when the price crosses their
    level, checked every 30 seconds in market hours.
  - A gap through a stop fills at the current price.
  - When one OCO child fills, its sibling is cancelled in the same
    transaction.
  - ALERT creates a wake request instead of trading. This is also how an
    agent's "wake me if NVDA hits $X" follow-up is stored (F8).
  - An oversell at fill time is FAILED with a reason. Cash and shares stay
    unreserved.
- **Price safety:** prices come from the freshness-guarded quote path, never
  a stale or NaN tick. An optional dwell time requires the price to stay
  past the level for N seconds before filling.
- **Circuit breaker:** if N stops fire for one fund in a day, pause new buys
  and alert on LINE.
- **Back-out tools (Part 5):**
  - an armed-orders toggle stored in the database (`stock-agent orders
    armed on|off`; env `STOCK_AGENT_ARMED_ORDERS` is only the boot-time
    default);
  - `stock-agent orders cancel --fund <f> --armed`;
  - `ops/import_levels.py <fund> --export`, which writes armed orders back
    to the markdown registry.
- **Audit:** every stop fill is journaled with the price samples that
  triggered it.
- **API:** `POST /api/trade` accepts the new fields. `GET /api/orders` and
  `_portfolio_snapshot` show armed levels.
- **Migration:** `ops/import_levels.py <fund>` parses the markdown level
  registry. It runs as a dry run first and shows a diff to approve. Keep the
  markdown read-only for a week; the retro compares it with the armed orders.
- **Tests:**
  - A stop above the price doesn't fill at the open.
  - A crossing fills.
  - A gap fills at the gap price.
  - OCO cancels the sibling.
  - An unfilled parent's children never arm.
  - An oversized stop fails cleanly.
  - The circuit breaker trips.
  - Existing queue tests still pass.

#### 1d. Per-fund risk limits
- **Schema:** `accounts.max_position_pct` and `accounts.max_drawdown_pct`
  (nullable). Set by `stock-agent fund limits <fund> --conc 25 --dd 20`.
- **Enforcement:** `execute_trade` rejects a BUY that breaches concentration,
  and any BUY while drawdown exceeds the limit. SELLs are always allowed.
  Drawdown is computed once per round or cached, not per trade.
- **Acceptance:** an over-concentrated order gets a clear `PortfolioError`,
  logged in the journal.

#### 1e. Fund memory and lessons in the database
- **Schema:**
  - `fund_memory(account_id, section, body, updated_at)`, with a
    server-enforced size cap.
  - `lessons(id, account_id, text, source_round_id, score, uses,
    retired_at)`.
- **API:**
  - `GET /api/funds/{fund}/memory`: open.
  - `PUT .../memory/{section}`: token-gated, returns 413 over the cap.
  - Lessons endpoints.
- **Back-out tool (Part 5):** `ops/import_memory.py <fund> --export` writes
  the database sections back to the markdown memory file.
- **Migration:** `ops/import_memory.py` resolves the live file with
  `memfile.py` and dry-runs first. The markdown is kept as an archive.
- **Retires:** `memwrite.py`, `condense_memory.py` and most of `memfile.py`.

#### 1f. Server-side round context and "nothing changed"
- **Endpoint:** `GET /api/rounds/{fund}/context` returns what
  `round_context.py` prints today, plus `changed_since_last_round` and
  `reasons`.
- **Thin client:** `round_context.py` calls the endpoint and prints
  `MARKET CLOSED / HOLIDAY → exit` first.
- **Quiet rounds end fast:** a trade round that sees nothing changed records
  `skipped` and stops after one call.

#### 1g. Auth toggle for the trader path: OAuth by default
- **Today:** `ai/trader.py:240` builds its own client with
  `Anthropic(api_key=config.anthropic_api_key)`, bypassing `ai/client.py`.
  The analyst and summarizer go through `build_client()`, gated by
  `STOCK_AGENT_USE_OAUTH_TOKEN`.
  - Side issue: `config.ai_enabled` is true when *either* credential is
    set. With only the OAuth token configured, the trader passes that check
    and then builds a client with no API key, so it fails at call time
    instead of raising `AIUnavailableError`. 1g fixes this.
- **New env flag `STOCK_AGENT_TRADER_AUTH`**, covering the built-in trader
  (`/api/ai/run`, `stock-agent ai-run`, the auto-trade loop) and the event
  worker (3d):
  - `oauth` (**default**): `CLAUDE_CODE_OAUTH_TOKEN`.
  - `api_key`: `ANTHROPIC_API_KEY`, as today.
  - `oauth_with_fallback`: OAuth, retried once with the API key on an
    authentication error (not on a 429, so a rate limit never silently
    moves to paid billing). Note: this does **not** rescue the most likely
    OAuth misconfiguration, a missing identity block, because that comes
    back as a 429 too (see the 429 rule below).
- **Telling a real rate limit from a config error:** on the OAuth path, a
  missing Claude Code identity block returns a 429 **with no rate-limit
  headers**. So:
  - a 429 **with** rate-limit headers is a real limit: back off, re-queue,
    pause event rounds for a cool-off period;
  - a 429 **without** them is an auth configuration error: alert on LINE
    and stop. Don't treat it as a rate limit, which would stall silently.
- **The analyst and summarizer keep their own gate**
  (`STOCK_AGENT_USE_OAUTH_TOKEN`), unchanged.
- **Code shape:**
  - `ai/client.py` gains a purpose-aware mode: `build_client(config,
    purpose="trader")` and `system_prompt(prompt, config,
    purpose="trader", cache=True)`.
  - The Claude Code identity block is prepended exactly when that purpose
    is on OAuth; `cache=True` puts `cache_control` on the prompt block.
  - `trader.py` switches to `build_client` and `system_prompt` for both of
    its calls (research and decision).
  - A per-purpose availability check raises `AIUnavailableError` naming the
    missing variable. The existing graceful-degradation rule holds: the CLI
    prints the message and exits 1; HTTP returns 400.
  - `.env.example` documents the flag.
- **Tests** (no network; the client is stubbed):
  - the mode picks the right credential;
  - the identity block is present exactly when the mode is OAuth;
  - a missing token raises `AIUnavailableError` with the variable name;
  - the fallback triggers on an authentication error but not on a 429;
  - existing trader tests pass in `api_key` mode.
- **Merge gate (the default *is* the switch):** `STOCK_AGENT_AI_INTERVAL`
  is set in `.env`, so the auto-trade loop and `/api/ai/run` change auth the
  moment 1g deploys and the server restarts. Either ship 1g with `api_key`
  as the default and flip it after the check below, or make the check a
  condition of merging. Defaulting to OAuth reverses CLAUDE.md's current
  "OAuth off by default" convention; the CLAUDE.md update must say so.
- **The check:** run one round on a scratch
  database (`STOCK_AGENT_DB=/tmp/... stock-agent ai-run`) in OAuth mode, to
  confirm the `web_search` research call and structured output work over
  OAuth. `ai-run` has no dry-run flag; the scratch database is what keeps
  the live ledger untouched.
- **Back-out:** set `STOCK_AGENT_TRADER_AUTH=api_key` and restart the
  server.

### Phase 2: agent interface and research tools

#### 2a. Research tools (A4). These come before event rounds.
**Measured connector usage**, 962 fund runs, Sep 22 – Oct 6:

| Connector | Calls | What it's used for |
|---|---|---|
| Control your Mac (osascript) | 2,839 | Shell bridge, not needed outside Cowork |
| Cowork sandbox bash / web_fetch | 1,239 | Sandbox tools, not needed outside Cowork |
| Massive (incl. a likely second instance) | ~395 | Mostly `call_api` for quotes and aggregates |
| Alpha Vantage | ~84 | `IPO_CALENDAR`, `CONGRESS_TRADES`, `GLOBAL_QUOTE`, `COMPANY_OVERVIEW`, `NEWS_SENTIMENT`, `EARNINGS_CALENDAR` |
| Bright Data | ~31 | `search_engine`, `scrape_as_markdown` |
| Gmail | 22 | Already covered by `notify.py` through Mail.app |

That is four providers, about a dozen endpoints, and roughly one external
call every two rounds.

- **Main path: thin REST wrappers.**
  - Lives in `data/research.py`, with a server-side cache shared across
    funds (quotes on the existing short TTL, news about 15 minutes).
  - One interface per capability, with fallbacks (quotes fall back to
    yfinance and Finnhub).
  - Quota counters on `/ops`.
  - A failing provider means the round proceeds without that data and
    never fails.
  - `GET /api/research/{ticker}` exposes it.
- **Check first:** confirm each Alpha Vantage function exists in their REST
  API before writing its wrapper. `CONGRESS_TRADES` may exist only in their
  MCP server.
- **Long tail:** a local MCP client inside the platform (Python `mcp` SDK)
  connects to a provider's MCP server and runs its tools locally, so the
  platform still caches, stubs and logs. The API's built-in MCP connector
  (beta `mcp-client-2025-11-20`) is the simpler fallback, without cache,
  stubs or logging.
- **Tool names match the prompts:** event rounds reuse the Cowork prompt,
  which names `call_api`, `IPO_CALENDAR` and so on. Either use the same
  names or map them in the event-round instructions.
- **Keys:** `MASSIVE_API_KEY`, `ALPHAVANTAGE_API_KEY`,
  `BRIGHTDATA_API_TOKEN` in `.env`. Check free and basic tiers on each
  provider's pricing page; cached volume is small.
- **Tests:** against recorded provider responses (fixtures), so a format
  change shows up in `pytest` without live calls.
- **Limited blast radius:** Cowork rounds keep their connectors. Only event
  rounds depend on these tools during the pilot.

#### 2b. MCP server (F1)
- **Where:** `src/stock_agent/mcp_server.py`, started by `stock-agent mcp`
  (stdio). It calls `service.*` directly, like the CLI. Add `mcp` as an
  optional extra.
- **Tools:**
  - `get_context`, `get_quote`, `research` (2a), `history`
  - `place_order` (with stop and target), `set_level`, `cancel_order`
  - `journal_write`, `get_memory` / `put_memory`, `record_round`
- **Acceptance:** Cruise runs a full Cowork day on MCP tools only, with no
  osascript curl. Compare errors and tokens on `/ops`.

#### 2c. One prompt template, tokens out (A6 + A7)
- **Files:** `ops/funds.toml` (per-fund settings) +
  `ops/prompt_template.md`. `ops/render_prompts.py` writes
  `ops/prompts/<fund>.md`, which you paste into Cowork.
- **No tokens in the template:** helpers resolve fund → token from
  `ops/fund_tokens.json` (or the Keychain later). Rotate every token
  afterwards.
- **Split schedule** (one cron per Cowork task, Mac local time, assumed
  Eastern):
  - per-fund trade task `0,20,40 10-15 * * 1-5`. The first scheduled round
    is at 10:00, so event rounds cover the 9:30–10:00 open. Add a 9:40 round
    (a separate task) if the performance page shows the open is missed.
  - shared desk task `0 9,16 * * 1-5` (9:00 brief, 16:00 wrap + retro)
  - a third task at `40 16` only if the retro needs the settled data
- **Pull this forward** if the event-round "these steps don't apply here"
  note grows beyond three lines.

### Phase 3: event rounds and agent-scheduled follow-ups, alongside Cowork (F2, F8)

**Who does what after this ships:**

| Work | Where | Model? |
|---|---|---|
| Brief, scheduled trading, wrap, retro | Cowork, unchanged | Yes |
| Stop and target fills | Platform 30s loop (1c) | No |
| Event rounds and agent-requested follow-ups | Platform event worker | Yes, scoped at first |

**It works if three conditions hold:**
1. **One round per fund at a time:** the lock in 3b.
2. **Research tools exist:** 2a.
3. **Hard caps and dry run:** 3e.

**Requires:** 1a (WAL), 1b (rounds table) and 2a (research tools). Level
triggers also need 1c.

#### 3a. Agent profiles
- **Table `agent_profiles`**, one per AI account:
  - `cowork_task_id`
  - `prompt_path`, `prompt_body`, `prompt_sha256`, `prompt_synced_at`
  - `cowork_model` and `cowork_cron` (a mirror)
  - `settings` JSON (concentration, drawdown, journal limit, risk profile)
  - `reactive` JSON: `enabled`, `dry_run` (default true), triggers and
    thresholds, `cooldown_min`, `max_event_rounds_per_day`,
    `max_event_tokens_per_day`, `max_self_wakes_per_day`,
    `min_self_wake_interval_min`, `scope` (`wake_ticker` | `fund`, default
    `wake_ticker`), `event_model` (the same as the Cowork model during the
    pilot, so the comparison isolates the setup; free choice afterwards)
- **Sync:** `stock-agent agent sync [fund]` imports one-way from
  `~/Documents/Documents - Mac/Claude/Scheduled/<task>/SKILL.md` and
  `scheduled-tasks.json`.
  - The platform never writes Cowork's files.
  - A changed hash means **drift**, and event rounds refuse to run until
    re-synced.
- **API:**
  - `GET /api/agents[/{fund}]`: open, without the prompt body.
  - `PUT /api/agents/{fund}/reactive`: token-gated.

#### 3b. Per-fund round lock
- **Table `round_leases`:** `holder` (`cowork|event`), `round_type`,
  `acquired_at`, `expires_at` (15-minute default TTL).
- **API:**
  - `POST /api/rounds/{fund}/lease` returns 200, or 409 with the current
    holder.
  - `DELETE` releases it.
- **Cowork needs no prompt edit.** `round_context.py` already runs first in
  every scheduled round and already tells the prompt the round type. It
  takes the lock, or prints `ROUND TYPE: SKIP (event round in progress)`.
- **Memory file:** because the lock serializes rounds, event rounds may
  write the memory file through `memwrite.py`. The fallback is that event
  rounds only journal and trade.

#### 3c. Event detection (in the server's 30-second loop)
- **Table `wake_requests`:** `account_id`, `reason`, `ticker`, `detail`,
  `status` (`pending|claimed|done|dropped`), `round_id`, plus:
  - `fire_at`: a timed wake isn't due until then;
  - `expires_at`;
  - `requested_by` (`detector`, `agent` or `user`).
- **Triggers:**
  - a held stock moves more than X% since the fund's last round
  - earnings today or tomorrow (once per stock per day)
  - an order filled or failed
  - a LINE nudge (`POST /api/agents/{fund}/wake`)
  - after 1c, an ALERT level crossed or a stop or target filled
  - **agent-scheduled follow-ups (F8):** a timed `fire_at` reached, an
    agent-set alert level crossed, or an agent-chosen event (for example
    "the morning after AAPL earnings")
- **Self-wake limits** stop follow-ups becoming a permanent extra schedule:
  - each fund has a daily cap on self-scheduled wakes and a minimum
    interval between them;
  - every self-wake carries `expires_at`;
  - a self-wake that fires and finds nothing changed (1f) still counts
    against the cap.
- **Cooldown** per trigger and fund. It also resets after each scheduled
  round, which matters more now that the schedule isn't slowing.
  Duplicates are merged. A kill switch per trigger.
- **Price safety:** prices only from the freshness-guarded paths.
- **Logging only for one week:** `/ops` shows what *would* have fired.

#### 3d. Event worker
- **Process:** `stock-agent agent run-wakes`, its own process under
  launchd, so server restarts don't kill rounds. It calls the Claude API
  directly from Python.
- **Loop:**
  1. Claim a wake.
  2. Check the guardrails (3e).
  3. Take the lock.
  4. Build the round:
     - **system:** the profile prompt, cached for 1 hour, plus a short note
       that Cowork's operational steps don't apply.
     - **auth:** per `STOCK_AGENT_TRADER_AUTH` (1g; default OAuth):
       `build_client(config, purpose="trader")`, with the
       `system=` value built through `system_prompt(..., purpose="trader")`.
       On the OAuth path
       the first system block must be exactly the Claude Code identity
       line, or the API returns a misleading 429. The fund prompt goes in
       the second block, with `cache_control`; `system_prompt()` needs a
       small extension to attach it.
     - **context:** the server-built context (1f) plus the wake reasons.
     - **tools:** the research tools (2a), `get_quote`, `history` and
       `request_wake` (F8). The round can investigate across several tool
       steps before deciding, within a per-round turn and token budget.
     - **output:** structured decisions (action, ticker, quantity, thesis,
       confidence, invalidation, suggested level changes).
  5. Carry out the decisions through `place_order`.
  6. Journal with `holder=event`, notify through `notify.py`, record the
     round, release the lock.
- **Scoped mandate at first, enforced in `place_order` for
  `holder=event`:** while `scope=wake_ticker`, an event round may act only on
  the ticker(s) in its wake. That means running or adjusting their levels,
  adding within an existing level band, or selling. The scope is there for
  safety during the pilot, not cost; Phase 5 widens it.
- **Dry run is enforced at the trade endpoint,** not by the prompt.
- **Review loop:** the fund's own nightly retro reviews event-round journal
  entries, so the Cowork agent checks the event agent.
- **Back-out tools (Part 5):** `stock-agent agent release-leases --holder
  event` and `stock-agent agent wakes --drop-pending`. A clean shutdown
  stops claiming new wakes, lets in-flight rounds finish and release their
  locks, then exits.
- **Recovery:** a wake left half-done by a crash goes back to the queue; the
  lock expires on its own.
- **Runtime decided (2026-10-09): this in-platform worker.** Headless
  `claude -p` is kept only as Plan B in Part 5: it needs a login decision,
  and its connectors aren't available outside Cowork anyway.

#### 3e. Guardrails (in code). Protection against runaway loops and overtrading, not budget.
- Market hours only. Timed follow-ups set outside market hours fire at the
  open.
- Per fund, per day: a round cap, a self-wake cap, and a token cap. Plus a
  **global daily token cap across all funds**, so event rounds can't use up
  the subscription limits that Cowork rounds and your interactive sessions
  share. On the OAuth path there's no per-token bill and the console spend
  limit doesn't apply, so these caps are the only backstop.
- A per-round turn and token budget, which bounds multi-step research.
- A global kill switch, stored in the database and flipped by API or CLI so
  it works without a restart (`STOCK_AGENT_REACTIVE` is only the boot-time
  default), plus per-fund and
  per-trigger switches.
- Dry run by default.
- A LINE alert when a cap is hit or the worker fails twice in a row.

#### 3f. Visibility
An agent panel on `/ops` per fund shows:
- prompt hash and drift
- Cowork model and schedule
- reactive status and current scope
- wakes fired, merged and dropped, split by detector, agent and user
- pending self-scheduled follow-ups
- reaction latency
- event-round outcomes next to scheduled rounds, with cost alongside
- research API quota

#### 3g. Gate before any fund leaves dry run
A set of test scenarios (made-up wakes with expected outcomes) must pass:
- the Oct 3 repeat-add pause holds;
- a stale no-add ceiling blocks adds;
- an out-of-scope ticker is refused;
- a failing provider doesn't break the round;
- a round that requests a wake inside the minimum interval, or over the
  daily cap, is refused.
- **on the OAuth path, confirm each API feature the worker uses**:
  structured output, prompt caching, multi-step tool use, and the
  `web_search` server tool. The summarizer already uses structured output
  over OAuth; the others are unverified.

Dry run is journal-only, so it can run on all funds in parallel rather than
one at a time.

### Phase 4: smarter behaviour

#### 4a. Decision records and nightly grading (F4)
- **Schema for decisions:** a JSON schema for `ai_round` payloads (action,
  ticker, thesis, confidence, invalidation, horizon), HOLDs included.
- **Nightly grading:** grade decisions whose horizon has passed (extends
  `ops/eval_grade.py`), score lessons, and retire low scorers after N uses.
- **Smaller context:** 1f includes the top-K lessons instead of the whole
  memory.

#### 4b. Shared morning analyst (F5)
- **Table `briefs`:** one brief per trading day, written by the desk task.
  It's included in 1f and `/api/context`.
- **Fund rounds drop their own scans.**
- **Acceptance:** brief cost on `/ops` falls to about a quarter.

#### 4c. You in the loop through LINE (F6), across both repos
- **stock-agent:**
  - an `approvals` table;
  - orders above a per-fund notional threshold go to approval;
  - `POST /api/approvals/{id}`, gated by your token;
  - an expired approval counts as a veto.
- **line-bot:** Approve and Veto buttons, "why did <fund> hold?", and
  "nudge <fund> …" (which creates a wake).

#### 4d. Leaderboard (F7)
- **Metrics:** `risk_metrics` already has Sharpe, Sortino, Calmar and
  drawdown. Add win rate, concentration, and P/L per token dollar (from 1b).
- **Display:** `GET /api/leaderboard` feeds the stats home.

### Phase 5: widen event rounds, then decide the runtime
- **Widen scope in steps, per fund, each step gated** the same way as
  leaving dry run (3g scenarios, plus the retro reviewing event rounds):
  1. `wake_ticker`: today's scope.
  2. **New positions with approval:** event rounds may open new positions
     or rebalance, but those orders go to LINE approval (4c).
  3. `fund`: full autonomy for event rounds.
- **Free model choice for event rounds** once the same-model pilot is done.
  The leaderboard (4d) shows whether a stronger model earns its place.
- **Schedule changes are optional.** Change the Cowork cadence only if the
  performance page shows it helps, for example if event rounds and
  follow-ups now catch what scheduled rounds used to.
- **Full runner only if the data supports it:** the event worker takes over
  scheduled rounds for one fund in a side-by-side week, then the Cowork task
  is disabled. Load the current SDK and API docs before building this part.

---

## Part 4: Risks and controls

| Drawback | Control | Where | Gate |
|---|---|---|---|
| **Two agents act differently on one fund** | Scoped mandate enforced in `place_order` | Code | Out-of-scope order rejected in a test |
| | Same model as the Cowork task during the pilot | Config | Profile shows matching models |
| | Event rounds journaled `holder=event`; the nightly retro reviews them | Code | First retro after a live event round comments on it |
| | Test scenarios (3g) before leaving dry run | Code | All pass |
| **Widening scope is where differences bite:** two decision-makers on portfolio shape | Widen in steps; new positions go through LINE approval before full autonomy; each step gated like leaving dry run | Code + process | Gate passes per step, per fund |
| **More rounds, more churn:** schedule + events + follow-ups mean more decisions and more journal and memory writes (Rocket once wrote ~22 status lines a day) | Scoped mandate, cooldowns that reset after scheduled rounds, daily round caps, memory in the database with a size cap (1e), and the Oct 3 "held rounds write nothing" rule | Code | Memory size and journal entries per day on `/ops` stay flat |
| **Self-scheduled wakes become a permanent extra schedule** | Daily self-wake cap, minimum interval, `expires_at`; a "nothing changed" self-wake still counts | Code | Self-wake cap test; self-wakes per day on `/ops` |
| **Runaway loop or overtrading** | Per-round turn and token budget, daily round and token caps per fund, global daily token cap, kill switches | Code | Limits set; cap-hit alert test |
| **Event rounds eat the shared subscription limits.** The OAuth token draws on the same Claude subscription as the Cowork fund rounds and your interactive sessions, so heavy event rounds could slow or block those | Global daily token cap; on a real rate-limit 429 (one with rate-limit headers), back off, put the wake back in the queue, and pause event rounds for a cool-off period with a LINE alert; a 429 without those headers is an auth configuration error and alerts instead (1g); prompt caching to cut usage; event rounds pause before Cowork rounds would be affected | Code | 429 test re-queues the wake and pauses; token use per day on `/ops` |
| **Safety gates slow down what you want** | Shorter calendar, same gates: one week of logging only; dry run on all funds in parallel | Process | — |
| **Stops fire on noise** | Fresh-price checks, optional dwell time, circuit breaker, alerts for soft levels | Code | Circuit-breaker test |
| | Stop fills journaled with the triggering prices | Code | Entries carry samples |
| | Import preview; markdown kept a week and compared daily | Process + script | No differences for 5 trading days |
| **Gaps fill below the stop** | Realistic behaviour; shown in the fill journal | — | — |
| **Server complexity, concurrent writers** | Event worker in its own process; WAL mode; short transactions; re-queue on crash; locks expire | Code | Server restart mid-round loses nothing; concurrent-writer test |
| **Research-tool maintenance** | One interface per capability with fallbacks; fixture tests; quota counters; graceful degradation; Cowork keeps connectors during the pilot | Code | Provider-failure test |
| **Provider keys and limits** | Check free tiers; caching keeps volume low | Process | Quota counters on `/ops` |
| **Usage goes up** (the schedule stays; event rounds and follow-ups are added on top). On the OAuth path this shows as subscription usage, not a bill. Tracked, not a design driver | 1-hour prompt cache; structured output; token caps; token use (and a list-price equivalent) on `/ops` | Code | `cache_read_input_tokens` > 0 on repeat rounds |
| **Prompt written for Cowork** | Short "steps don't apply" note; move to the template (2c) if it grows past three lines | Process | — |
| **More moving parts overall** | Exit criterion + rollback per phase; flags default to off; each step names what it retires | Process | Rollback note exists before each phase |
| **Mac must be awake** | Same as today; the worker doesn't need the desktop app | — | — |

---

## Part 5: Backup and back-out plan

**The baseline never goes away.** The Cowork scheduled rounds keep running
through every phase, with their own connectors and their own model. Every
new piece sits behind a flag that defaults to off. Turning a flag off
returns that part of the system to how it works today. Nothing in this plan
removes a way the funds currently operate until a later step has proven
itself.

### Before each phase
- **Back up the live database:**
  `sqlite3 stock_agent.db ".backup backups/stock_agent-<date>-pre-phaseN.db"`
  (add `backups/` to `.gitignore`).
  - **The backup is for repairing corruption only, never for backing out a
    feature.** Restoring it erases all real paper-trading history after the
    backup point.
  - Back out features with the switches and steps below instead.
- **Try it on a scratch copy first** (`STOCK_AGENT_DB=/tmp/...`), as the
  ground rules require.
- **Write the rollback note:** which flags go off, in what order, and what
  to check afterwards.

### Switches

The server doesn't hot-reload, so an environment variable only takes
effect after a restart. **Every switch therefore also exists as a
database-backed toggle,** flipped through the API or CLI, which takes effect
on the next loop tick (within about 30 seconds). The environment variable is
the boot-time default. **The one exception is the auth mode
(`STOCK_AGENT_TRADER_AUTH`), which is read at boot only and needs a
restart.**

| Switch | Speed | Turns off | Falls back to |
|---|---|---|---|
| Global reactive toggle (`PUT /api/agents/_global/reactive`; env default `STOCK_AGENT_REACTIVE`) | Immediate | All event rounds and follow-ups | Cowork schedule only (today) |
| Per-fund `reactive.enabled=false` | Immediate | One fund's event rounds | That fund on Cowork only |
| Per-fund `reactive.dry_run=true` | Immediate | Event-round trading for one fund | Event rounds journal only |
| Per-fund `scope=wake_ticker` | Immediate | Wider scope (Phase 5) | Event rounds act only on the stock that woke them |
| Per-trigger switch | Immediate | One trigger type, e.g. self-wakes | Other triggers keep working |
| Armed-orders toggle (`stock-agent orders armed off`; env default `STOCK_AGENT_ARMED_ORDERS`) | Immediate | Stop, target, limit and alert processing | Armed orders stay stored but don't fire; queued market orders fill at the open as today |
| `STOCK_AGENT_TRADER_AUTH=api_key` (1g) | On restart | OAuth for the trader path and event worker | `ANTHROPIC_API_KEY` billing, which takes those calls off the shared subscription limits |
| Global daily token cap (event worker) | Immediate | All event rounds once the cap is hit | Cowork schedule only for the rest of the day |

### What goes wrong, and the fallback

| Failure | Immediate response | Fallback plan |
|---|---|---|
| **Event rounds make poor decisions** | Set the fund back to `dry_run`, or narrow its scope | Keep event rounds journal-only as "second opinions" the Cowork round reads; or disable them and keep only the platform-run stops (1c), which need no model |
| **Event rounds and Cowork rounds conflict on a fund** | Disable that fund's event rounds | Keep event rounds for fills and alerts only (no new trades); revisit after the template (2c) unifies the rules |
| **Self-scheduled follow-ups run away** | Turn off the self-wake trigger | Keep detector and user wakes; reintroduce self-wakes with a lower cap |
| **The event worker crashes or hangs** | Locks expire on their own; the watchdog alerts on LINE | Cowork rounds carry on regardless; restart the worker under launchd |
| **The in-platform worker underperforms Cowork rounds** | Back to dry run | **Plan B:** run event rounds with headless `claude -p` on the Mac, using the same profiles, locks and wake queue (needs a login decision). **Plan C:** Cowork only, made more dynamic: `round_context.py` puts pending wakes and agent follow-ups first, and the trade task runs more often (e.g. every 10 minutes) |
| **A research provider fails or hits its limit** | That data is skipped; the round carries on | Fallback source per capability (quotes: yfinance and Finnhub); then a local MCP client for that provider; then the API's MCP connector. Cowork rounds keep their connectors throughout |
| **Stops misfire** (bad tick, wrong level) | The circuit breaker pauses buys; turn off the armed-orders toggle | Cancel the fund's armed orders (`stock-agent orders cancel --fund <f> --armed`, built in 1c). The markdown level registry is kept read-only for a week after import, so the old way still works |
| **A level import was wrong** | Cancel the imported orders | Re-run the import from the kept markdown file, with preview |
| **WAL mode causes trouble** | Set `PRAGMA journal_mode=DELETE` (reversible) | Run the event worker inside the server process instead of separately, accepting that restarts interrupt rounds |
| **A migration misbehaves** | Migrations only add columns and tables; existing code ignores them | Restore from the pre-phase backup only if data was damaged; otherwise leave the unused columns in place |
| **Memory in the database causes problems** | Funds keep reading the markdown archive | Re-export the database sections to markdown with `ops/import_memory.py --export` (built in 1e) |
| **OAuth token expired or rejected** | `AIUnavailableError`; event rounds skip; LINE alert | Refresh with `claude setup-token`. Cowork rounds are unaffected. Optional, off by default: fall back to `ANTHROPIC_API_KEY` if one is configured |
| **Subscription rate limit hit (429 with rate-limit headers)** | Back off, re-queue the wake, pause event rounds for a cool-off period | Lower the global token cap; Cowork rounds continue |
| **429 without rate-limit headers** (missing identity block, an OAuth config error) | Alert on LINE; event rounds stop | Fix `system_prompt()`; or set `STOCK_AGENT_TRADER_AUTH=api_key` and restart |
| **Anthropic API outage** | Event rounds skip | Cowork rounds may be affected too, since they use the same service; platform-run stops keep working because they need no model |
| **LINE approvals fail** (bot down, tunnel issue) | Approvals expire and count as vetoes | Narrow event-round scope back to `wake_ticker` until approvals work |
| **The Mac is off or asleep** | Same as today: nothing runs | Platform-run stops resume at the next price check once the server is back; a watchdog alert flags the gap |

### Back-out steps per phase (ordered)

Each phase's steps return it to how things worked before the phase.

**Phase 3, event rounds and follow-ups:**
1. Turn off the global reactive toggle, or the fund's toggle. No new rounds
   start.
2. Wait for in-flight event rounds to finish and release their locks.
   Stopping the worker first would leave `event` locks held until they
   expire (up to 15 minutes), so Cowork rounds would print SKIP meanwhile.
3. Stop the worker's launchd job.
4. Hard-stop case only: `stock-agent agent release-leases --holder event`.
5. Drop pending wakes: `stock-agent agent wakes --drop-pending`.
6. Verify (see below).

**Phase 1c, platform-run stops and alerts:**
1. Turn off the armed-orders toggle. Stops stop firing.
2. Export the current levels back to markdown:
   `ops/import_levels.py <fund> --export`. After a live week the model
   will have moved or retired levels in the database, so the old markdown is
   stale; regenerate it before Cowork reads it again.
3. Cancel the fund's armed orders:
   `stock-agent orders cancel --fund <f> --armed`.
4. Verify that queued market orders still fill at the open.

**Phase 1e, memory in the database:**
1. Export the database sections back to the markdown memory file:
   `ops/import_memory.py <fund> --export`.
2. Point the fund back at its markdown file (Cowork already reads it).
3. Leave the tables in place; nothing reads them.

**Phase 1a, WAL mode:** set `PRAGMA journal_mode=DELETE` with the event
worker stopped, then restart the server.

**Phase 2, research tools and MCP server:** turn off event rounds
(above). Cowork rounds never depended on these tools.

**What stays after backing out, by design:** trades made by stops or event
rounds are in the ledger permanently, because the ledger is the source of
truth. The next scheduled round sees them in its context and journal, as it
sees any fill today.

### Verifying you're back
- One Cowork round completes with a normal round type (not SKIP).
- `/ops` shows only `holder=cowork` rounds since the back-out.
- Zero pending wakes; no event locks held.
- Zero armed orders fired since the toggle went off (1c back-out).
- The markdown level registry and memory file match the last export
  (1c and 1e back-outs).

### Point of no return
There isn't one in this plan. The first step that removes something is the
optional full runner in Phase 5, which disables a fund's Cowork task. Its
backup is to re-enable the Cowork task (`enabled: true` in
`scheduled-tasks.json`, with the app quit).

---

## Sequence, dependencies, open decisions

| Phase | What | Main payoff |
|---|---|---|
| 0 | Notify over localhost, AI Fund decision, OAuth path check, provider keys (Rocket's model optional) | Fewer notification failures; unblocks research tools |
| 1 | WAL, rounds table + agent-performance page, stop/target/alert orders, risk limits, memory in DB, server-side context, trader auth toggle (OAuth) | Measurement of agent performance; stops fire on time; limits enforced |
| 2 | Research tools, MCP server, prompt template + tokens out + split schedule | Better context and typed, shared tools; one-edit rule changes |
| 3 | Agent profiles, round lock, event detection, **agent-scheduled follow-ups**, event worker, guardrails, dry-run gate | Funds think when it matters: seconds after a trigger, or when they asked to |
| 4 | Decision grading, shared brief, LINE approvals, leaderboard | Funds learn from outcomes; you steer from LINE |
| 5 | Widen event-round scope in gated steps; free model choice; optionally a full runner | Fully dynamic funds |

**Rollout for Phase 3:**
- **Week 1:** profiles, lock, rounds table, research tools.
- **Week 2:** event detection, logging only.
- **Week 3:** dry run on all funds in parallel (journal-only).
- **Week 4:** first fund live with low caps, then the rest as the gate
  passes.
- **Then:** Phase 5 scope widening.

**Dependencies:**
- 1a and 1b come first.
- 1c–1e feed 1f.
- 2a comes before 3d.
- 3d needs 1a, 1b, 1f, 1g and 2a.
- Level triggers need 1c, and so do F8's price-conditional follow-ups
  (they are ALERT orders). Timed and event follow-ups don't need 1c.
- 4c needs 1c.
- Phase 5 needs Phase 3 data.

**Open decisions for you:**
1. ~~Event-round runtime~~ **Decided 2026-10-09:** the in-platform worker
   calling the Claude API with `CLAUDE_CODE_OAUTH_TOKEN`. `claude -p`
   remains Plan B (Part 5).
2. **Provider keys:** Massive, Alpha Vantage and Bright Data in `.env`.
3. **Phase 0 choices:** AI Fund retire or keep; whether to change Rocket's
   model (optional).
