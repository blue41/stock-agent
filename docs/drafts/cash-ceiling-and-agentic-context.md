# Draft: cash ceiling for Rocket and Cruise, and a scoreboard for Agentic

Status: **draft, nothing applied.** The scheduled bots' prompts live in their
SKILL.md files on the Mac, not in this repo, so the prompt part below is text to
paste once Ian approves. The code part ships in this branch and does nothing
until it is switched on (`--cash-ceiling` is `off` by default; the two new
`STOCK_AGENT_AI_*` settings are unset by default).

## Why

At the Dec 3 close Rocket held about 47% cash ($40.2k of $85.9k) and Cruise about
60% ($57.8k of $96.7k). On the Dec 1-3 rebound that cash earned nothing, so half
of each book sat out the recovery while the losing names stayed in. A ceiling
keeps idle cash in the benchmark instead: if no name qualifies, the fund holds
SPY, so its worst case on the parked slice is "matched SPY", not "trailed SPY".

At Dec 3 prices (SPY 739.18) a 25% ceiling would park about:

| Fund   | Value   | Cash    | Over 25% | ~SPY shares |
|--------|---------|---------|----------|-------------|
| Rocket | $85,946 | $40,217 | $18,731  | 25          |
| Cruise | $96,705 | $57,847 | $33,671  | 45          |

Cost of the idea: more market exposure. On a Nov 5-type day (SPY -4.4%) the
parked slices would have lost about $820 at Rocket and $1,480 at Cruise.

## 1. Round context flag (in this branch)

`ops/round_context.py` takes three new options:

- `--cash-ceiling PCT` (default `off`): turns the block on.
- `--park TICKER` (default `SPY`): where idle cash goes.
- `--park-min PCT` (default `2`): the smallest excess, in % of fund, worth a
  ticket, so rounds never park crumbs.

With it on, each round prints, after RULE FLAGS:

```
CASH CEILING: cash 46.8% is above CASH_CEILING_PCT 25 by 18,730.50 -> this round: put the excess
into a name that passes your entry rules, or park it in SPY (~25 sh @ 739.18). Parking is not a
view: it keeps idle cash in the benchmark.
PARKED SPY: 20,400.00 (20.4% of fund) - fund a qualified buy by selling SPY first, before cash;
SPY is exempt from CONCENTRATION_FLAG_PCT
```

Outside a TRADING ROUND (brief, wrap, retro) it says "plan to deploy or park it
in the first trading round" instead. The park ticker is left out of the
single-name concentration flag; its drawdown flag still fires. Like every other
flag here it is advisory: the server does not enforce it.

Switch-on, per fund: append `--cash-ceiling 25` to the fund's existing
`round_context.py rocket ...` / `round_context.py cruise ...` call in its SKILL.md.

## 2. Prompt text for Rocket and Cruise (paste into each SKILL.md)

Add to the knobs block:

```
CASH_CEILING_PCT = 25        # Rocket; Cruise 25 (Ian's call: 30 keeps Cruise calmer)
CASH_PARK_TICKER = SPY
```

Add as a rule, after the cash-floor rule:

```
CASH CEILING RULE
- Round context prints CASH CEILING when cash is above CASH_CEILING_PCT of the fund.
  In a TRADING ROUND, put the excess to work this round: first into a name that
  passes your normal entry rules (sized by NEW_NAME_TRANCHE_PCT), and whatever no
  name qualifies for, into CASH_PARK_TICKER at the size the flag prints.
- Parking is not a thesis and needs no research. One park buy per day at most,
  and not before 10:00 ET or in the last 20 minutes of the session.
- PARKED shares are the first source of funds: to buy a qualified name, sell
  CASH_PARK_TICKER first and keep cash at or above CASH_FLOOR_PCT. Never sell
  parked shares just to raise cash above the ceiling.
- CASH_PARK_TICKER does not count toward CONCENTRATION_FLAG_PCT or any GROUP, and
  never triggers PROFIT_PROTECT trims. A DRAWDOWN flag on it is a market move:
  note it and hold; do not reassess it like a stock.
- In the wrap, report parked value and what it did vs the rest of the book.
- If CASH_CEILING_PCT ever sits below CASH_FLOOR_PCT, the floor wins: say so in
  the round and leave the cash.
```

## 3. Agentic: scoreboard, last rounds, watchlist (in this branch)

`ai/trader.py` now puts this between the cash line and the positions in every
decision prompt:

```
Fund scoreboard (benchmark: SPY buy-and-hold, after AI costs):
  Total value 98,390.00 USD (cash 174.00, 0.2%) · started with 100,000.00
  Since inception 2026-10-27: fund -1.61% · SPY ... · vs SPY ... pts
  Since 2026-11-05 (benchmark window, includes that day): fund ... · SPY ... · vs SPY ... pts
  AI cost logged since 2026-11-05: ~$... over N decided round(s) (...% of the starting value; ...)

Your last 3 decided round(s), newest first:
  2026-12-03 15:15 ET: BUY 5 NVDA filled @ ...; ... <summary>
```

- Total value uses the same live quotes as the positions list. If any held
  price is missing, the comparisons are dropped for that round (never guessed).
- The window line and the cost line appear only when
  `STOCK_AGENT_AI_BENCHMARK_SINCE` is set. For the proposed Jan 29 hurdle:
  `STOCK_AGENT_AI_BENCHMARK_SINCE=2026-11-05`. The cost is what the usage log
  holds (logging started with ba6904a), so it undercounts earlier rounds; the
  Anthropic Console stays the real bill.
- Last rounds skip idle skips and failed rounds, so they show decisions only.
- The system prompt gains one rule: the benchmark is SPY after AI costs, and
  holding SPY is a valid choice when no single name clearly beats it.
- Watchlist: `STOCK_AGENT_AI_WATCHLIST=AAPL,MSFT,...` replaces the fixed
  default. An explicit `watchlist` on `/api/ai/run` or `--watchlist` on the CLI
  still wins. Each ticker adds a 120-day snapshot and a research name, so a
  longer list costs more per round.

Prompt cost: the scoreboard and last rounds add roughly 150-300 input tokens a
round; the system-prompt change invalidates the prompt cache once.

## To switch on (after Ian's OK)

1. Merge, then on the Mac: pull, restart the server (no hot reload).
2. `.env`: `STOCK_AGENT_AI_BENCHMARK_SINCE=2026-11-05`, and optionally
   `STOCK_AGENT_AI_WATCHLIST=...`.
3. Rocket and Cruise SKILL.md: add `--cash-ceiling 25` to the round-context call
   and paste section 2.
