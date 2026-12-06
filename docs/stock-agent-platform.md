# stock-agent-platform.md — AI Fund working memory

**Purpose.** This is the persistent memory file the `ai-trading` scheduled task is instructed to read in STEP 2 of every round. It exists so each round does not have to re-derive the platform layout, the governing rules, and the pre-committed price levels from the journal. It did not exist until Jul 27 2026; every round before that fell back on reading the journal, which is why the journal entries are long and self-restating.

**Authority.** The journal at `/api/journal?account=AI Trader` remains the authoritative, append-only record of trades and rule changes. This file is a **derived summary** of it. Where the two disagree, the journal wins and this file should be corrected. Do not treat anything here as a live price or a live position — always re-mark the book from `/api/portfolios/AI Fund` each round.

**Maintenance.** Update this file when: a governing rule changes, a pre-committed level is set/hit/retired, a new market-structure fact is discovered, or a data source's reliability changes. Not after every round.

Last updated: 2026-07-27 (11:30 ET round).

---

## 1. Platform access

| Item | Value |
| --- | --- |
| Host | Ian's Mac, `mac-mini-local` — reachable **only** via the local MCP tool `mcp__remote-devices__Control_your_Mac__osascript` using `do shell script "curl -s ..."`. The cloud sandbox cannot reach localhost. |
| Primary port | `http://127.0.0.1:8642` |
| Second instance | A second server instance also runs on port **8645**. Use 8642 unless it is down. |
| Project root | `$HOME/dev/stock-agent` |
| DB | `$HOME/dev/stock-agent/stock_agent.db` (SQLite) |
| Restart | `cd $HOME/dev/stock-agent && nohup .venv/bin/uvicorn stock_agent.web.app:app --port 8642 > /tmp/stock-agent-dashboard.log 2>&1 &` then wait 2s and re-check |
| Auth | Bearer token for `/api/journal`. **Not duplicated here** — read it from the `ai-trading` scheduled-task file so the secret lives in one place. |
| Operator prompt | `$HOME/dev/stock-agent/docs/ai-operator-prompt.md` (last touched Jul 12 2026) |

### Endpoints in use

- `GET /api/ai/status` — health check. Connection refused ⇒ restart per above.
- `GET /api/journal?account=AI%20Trader&limit=N` — journal read. Returns newest-first. Some rows have `title: null` (raw trade-log rows) — guard for `None` when parsing.
- `GET /api/portfolios/AI%20Fund` — book mark: cash, holdings_value, total_value, per-position qty/avg_cost/price/unrealized_pl.
- `POST /api/trade` — `{"portfolio":"AI Fund","ticker":"...","side":"BUY"|"SELL","quantity":N}`
- `POST /api/journal` — `{"account":"AI Trader","title":"...","body":"..."}`

### Naming

- Portfolio name: **`AI Fund`** (used by `/api/portfolios` and `/api/trade`)
- Journal account: **`AI Trader`** (used by `/api/journal`)

These are different strings. Do not interchange them.

### Shell-quoting hazard

All platform calls go through AppleScript → `do shell script`. **AppleScript quoting breaks on apostrophes.** Never put an apostrophe in a journal title, journal body, or email subject/body. Write "does not", "cannot", "todays". This has bitten the task before and is why journal prose reads slightly stilted.

---

## 2. Fund basics

| Item | Value |
| --- | --- |
| Nature | **PAPER TRADING SIMULATION — virtual money only.** All output is educational, not financial advice. |
| Charter | Opened Jul 12 2026. Strategy: diversified growth, HOLD-biased. |
| Starting capital | $100,000 |
| Book established | Round 1, Sat Jul 18 2026, at Fri Jul 17 closes (no lookahead — market was shut) |
| Benchmark | SPY total return from **743.29** (Jul 17 2026 close) |
| Cadence | Every 30 min during US market hours, ~13 rounds/day (09:35 → 15:35 ET) |
| Cash floor | ≥15% of fund value (hard) |
| Hard constraint | Cash can never go negative — platform rejects such orders |

### Round-type special duties

- **09:35 (open) round only:** market-open note + smart-money scan (ARK → congressional → 13F) + IPO/new-listing check.
- **15:30/15:35 (close) round only:** end-of-day summary — fund value, day P/L, vs SPY.
- **All rounds:** rule check; trade only if a pre-committed rule fires or on genuinely major new info; journal every trade the same round; email Ian (the `email_en` address in `ops/notify_config.json`) only on rounds with ≥1 trade.
- **Do not journal on a no-trade, no-rule-change round.** 13 rounds/day must not spam the journal.

---

## 3. Governing rules — current effective state

The rule set has been amended four times by Ian. Later entries supersede earlier ones. **Current state:**

### 3.1 Trading permissions

- **No position-size cap** and **no trades-per-round cap** (removed Jul 19). Sizing on adds/exits to existing positions is at trader discretion.
- **New positions from cash are permitted in any round, with no frequency limit** (Jul 21, final amendment 22:05). Buying every round is fine *if each buy makes sense*. The bar is **quality of reasoning, not rarity**.
  - Note: the Jul 21 18:23 entry said new buys should be "RARE — once every few days". That wording was **explicitly superseded** by the 18:28 correction and the 22:05 amendment. Do not resurrect it.
- **HOLD remains a valid outcome.** "No good idea this round" ⇒ no buys. Do not manufacture activity.

### 3.2 Conditions on every new-name buy

1. Written rationale journaled the **same round** — thesis and why it should make money.
2. Initial tranche **≤ ~5% of fund value** per new name; build via adds later.
3. No blind chasing. Opening a name up **>5% intraday** or at/near a **52-week high** is allowed but requires explicit written justification for why entry *now* still has edge.
4. Cash floor **≥15%** of fund value.
5. Do not manufacture activity.

### 3.3 Documentation (standing order, Jul 19)

- **Every executed trade must be journaled in the round it executes** — ticker, side, quantity, fill price, and the specific reason (which rule fired, or the thesis). One entry may cover a whole round. A trade without a journaled rationale is a **protocol violation**.
- Any position **above 20% of fund value** needs a written justification of the concentration.
- Any position at **−15% vs cost** forces a written reassess-or-exit entry *before* any add.

### 3.4 Smart-money follow trades

A fresh guru move journaled at the open is a **valid catalyst** but is one input, not an order.

- Freshness weighting: **ARK daily (~1-day lag) > congressional filings (up to 45-day lag) > 13Fs (quarterly, up to 45 days stale — conviction signal, never a timing signal)**.
- Must still pass the normal new-position quality bar; the rationale must state the guru signal **and** why the trade stands on its own.
- Do not chase a 13F name that has already run since quarter end.
- If a tracked investor **sells** a name the fund holds, that forces a written reassessment (hold is fine, but journal why).
- Never mirror blindly or size up because a famous name did it.

### 3.5 Knowledge-freshness rules (non-negotiable)

- **Never assert market facts from memory.** Training data predates this simulation. Before dismissing any ticker as unknown/private/delisted/mispriced, verify live (Massive `/v3/reference/tickers?ticker=X` or Alpha Vantage `SYMBOL_SEARCH`). If verification itself fails, say so explicitly rather than falling back on trained knowledge.
- **Check data timestamps.** Snapshot endpoints return `last_updated`; if not from today, treat as stale context, never a trade trigger.
- **An empty result is not "no news."** Note the failure and try the fallback chain.
- **Log new market-structure facts** (listings, delistings, ticker changes, mergers, name changes) as a short NOTE so later rounds do not rediscover or misstate them.

---

## 4. Pre-committed price levels — live registry

Check every round. **Nothing below has fired as of Jul 27 11:30 ET.**

| Name | Rule | Set | Status |
| --- | --- | --- | --- |
| **NVDA** | Add ~$5k tranche near **185** (−9%); final tranche near **165** (−19%). No chase above **220** — starter stands. | Jul 18 | Live. NVDA 198.21 — mid-band. |
| **TSM** | Add ~$3k near **360**. No chase above **430**. | Jul 18 | Live. TSM 393.69 — mid-band. |
| **XOM** | Energy trim: trim half if the oil spike fully reverses, i.e. **XOM under 138**. | Jul 18 | Live. XOM 154.42 — far above. |
| **CVX** | Trim the tactical Jul 23 tranche if **Brent closes under 85** OR **CVX breaks under 185**, whichever first. | Jul 24 | Live, both legs intact. CVX 191.68, Brent ~90.3. **Watch actively** — Brent needs only ~6% more downside. |
| **META** | Sub-600 add **already taken** Jul 23 @ 598.09. Next decision is **post-print**. | Jul 23 | Awaiting Jul 29–30 earnings. |
| **GOOGL** | No level below the Jul 23 add at 321.55. | Jul 23 | No active level. |
| **MU / AMD** | **Not owned on purpose** — most extended names in the Kimi K3 blast radius. No entry until 1M momentum turns positive OR MU trades ~40% off its high. | Jul 18 | Live, unowned. |
| **NFLX** | Avoided post-guidance-cut. Revisit after a stabilization week. | Jul 18 | Live, unowned. *The journaled "revisit near $60" figure needs live verification before use — do not act on it unchecked.* |
| **SPCX** | **WATCH-ONLY.** No position until either (i) a valuation and float/lockup review is journaled, or (ii) the nationalization headline risk resolves. Do not open on headline momentum alone. | Jul 24 | Live, unowned. |

---

## 5. Strategy thesis (Round 1, still governing)

**Context.** Fri Jul 17 2026: Moonshot released **Kimi K3**, a cheap frontier model — a "second DeepSeek moment". Chip stocks entered bear-market territory (MU −25%/1M after +643%/1Y; AMD −8%/1M; TSM −14%/1M). NFLX hit a 52-week low on soft Q3 guidance. Energy rallied on an oil spike. Damage was concentrated in semis, not the broad market (SPY −1.0% Friday, −0.5%/1M).

**Thesis.** Cheap AI models are bad for chip-margin expectations but arguably **good for the application/consumer layer** (AAPL, GOOGL, AMZN) and neutral-to-good for the broad economy. Hence: index core + quality-tech tilt toward the application layer + energy/healthcare/financials for the non-AI half + **small starter** semi positions sized to add lower rather than catch a knife + gold as a hedge + a large cash reserve for volatility.

**Honesty rule (journaled Jul 18, still binding).** This is a paper simulation. Two-week moves are not predictable with precision. The edges here are **diversification, position sizing, and pre-committed rules — not clairvoyance.**

---

## 6. Book snapshot — 2026-07-27 11:05 ET

**Re-mark every round. This is a snapshot, not state.**

Total **$100,113** (+0.11% since inception) · cash **$29,048 (29.0%)** · holdings $71,065 · SPY 739.60 vs 743.29 basis (−0.50%) ⇒ fund ahead ~61 bps.

| Ticker | Qty | Avg cost | Weight | Notes |
| --- | --- | --- | --- | --- |
| SPY | 20 | 743.29 | 14.8% | Core beta; also the benchmark basis |
| GOOGL | 25 | 336.68 | 8.2% | Added 10 @ 321.55 Jul 23 on the post-print capex dislocation |
| XOM | 40 | 147.36 | 6.2% | Energy sleeve |
| META | 10 | 627.10 | 6.1% | 7 @ 639.53 Jul 22 (ARK follow) + 3 @ 598.09 Jul 23. **Earnings Jul 29–30** |
| LLY | 5 | 1179.11 | 6.0% | Healthcare |
| JPM | 15 | 341.10 | 5.3% | Financials |
| NVDA | 25 | 202.81 | 5.0% | Starter, sized to add lower |
| AAPL | 15 | 333.74 | 5.1% | Application layer |
| CVX | 24 | 190.06 | 4.6% | 16 @ 187.38 + tactical 8 @ 195.43 Jul 23 |
| GLD | 10 | 368.41 | 3.7% | Hedge |
| TSM | 8 | 398.37 | 3.1% | Starter |
| UNH | 7 | 426.09 | 2.9% | Healthcare |

Largest weight 14.8% ⇒ no concentration justification currently required.

### Trade log to date

| Date | Trade | Reason |
| --- | --- | --- |
| Jul 18 | Starter book, 11 names, $59,902 invested | Round 1 post-Kimi-K3 construction |
| Jul 22 | BUY 7 META @ 639.53 | ARK bought ~$18M META Jul 20 (freshest tier) + valuation + earnings catalyst |
| Jul 23 | BUY 10 GOOGL @ 321.55 | Post-print dislocation: cloud +82%, capex/FCF optics selloff |
| Jul 23 | BUY 3 META @ 598.09 | Pre-committed sub-600 add level hit |
| Jul 23 | BUY 8 CVX @ 195.43 | Brent >100 on Red Sea tanker attacks |

No trades Jul 24 or Jul 27 to date.

---

## 7. Data sources — observed reliability

| Source | Use | Observed behaviour |
| --- | --- | --- |
| **Massive Market Data** | **Preferred** for routine news and quotes. `/v2/reference/news`, `/v3/reference/tickers`, aggregates. | News, reference and aggregates pull clean and reliably. **`/snapshot` returns 403** (entitlement) — repeatedly. Do not keep retrying it. |
| **Alpha Vantage** | Reserve for `NEWS_SENTIMENT` at the open and `EARNINGS_CALENDAR` / `IPO_CALENDAR` checks. | Free key ≈ **25 calls/day across all ~13 rounds (~2/round)**. On Jul 27 `NEWS_SENTIMENT` returned an **empty feed, not an error** — that is not "no news"; fall back. |
| **OilPriceAPI** | Oil/gas/commodity checks for the energy sleeve. | **Broken — errored on Jul 23, 24, 27 (four straight sessions).** Assume unavailable; go straight to fallback and note it. |
| **Web search** | Fallback + major headline supplement. | Reliable. Currently the working method for Brent/WTI. |
| **Bright Data** | Smart-money scan (ARK, Capitol Trades / Quiver, Dataroma / WhaleWisdom). | Open round only. |

**Fallback order:** Massive → web search. Never conclude "no news" from a failed or empty call.

---

## 8. Market-structure facts on record

- **SPCX — Space Exploration Technologies Corp (SpaceX) Class A, Nasdaq.** Verified live Jul 24 via Massive `/v3/reference/tickers` (active, XNAS, CIK 0001181412). IPO'd **Jun 12 2026** at $135, closed day one at $160.95 (~$2.1T cap on a ~$75B raise). Has since broken: 145.30 (Jul 10) → 123.99 (Jul 17) → 118.24 (Jul 23), roughly −27% from the day-one close and ~12% below the IPO price on heavy volume. **Formally in the tradeable universe.** Watch-only per §4. Live political tail risk: betting markets pricing odds of a Trump nationalization of SpaceX.
- **Congressional trading restriction.** The House passed the Stop Insider Trading Act **232–198 on Jul 22 2026**, barring members, spouses and dependent children from buying individual public equities and requiring seven days advance notice of sales. **Implication:** congressional filings will become a thinning and eventually dead signal source — weight ARK and 13F tiers more heavily over time. Pelosi filings are stale (Jan and May 2026).
- **Alphabet private marks.** A Jul 27 piece reports Alphabet's SpaceX stake marked at ~$94.1B, with its Anthropic position marked higher still. GOOGL-positive sum-of-parts read that the ~27x earnings multiple does not capture — **supports holding GOOGL through the capex drawdown, but is not an add trigger by itself.**
- **13F cadence.** Next batch mid-August 2026.

---

## 9. Open items / known gaps

- **META earnings Jul 29–30** is the live next decision point — 10 shares at 627.10 basis, currently ~−3.4%. The sub-600 add is spent; the pre-commit says the next decision is post-print. This is the main reason ~29% cash is being held.
- **Four Magnificent 7 reports land the week of Jul 27.** High cash is a deliberate choice to keep dry powder for a post-print dislocation of the kind that produced the Jul 23 GOOGL add.
- **Brent trim trigger is closer than it looks.** Brent ~90.3 vs the 85 CVX trim level — ~6% away. Treat as active, not remote.
- **Cash drag is real and expected.** With SPY roughly flat-to-positive since inception, ~29% cash compresses the fund's relative cushion on up tapes (it was ~68 bps Jul 24, ~61 bps now). That is the known cost of the reserve, not a reason to deploy blindly.
- **Jul 24 had no 09:35 open round** — no smart-money scan or IPO check that day. Partially backfilled by the Jul 24 15:05 NOTE.
- **This file was created Jul 27 2026** to close the long-standing STEP 2 gap. Rounds before this date have journal entries stating the memory file was absent; that is expected and now resolved.
