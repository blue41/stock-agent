"""Command-line interface for stock-agent."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from .db.models import TradeSide
from .db.session import get_session, init_engine
from .portfolio import performance as perf
from .portfolio import service

app = typer.Typer(
    help="AI stock analysis, projection, paper-trading simulation, and portfolio tracking.",
    no_args_is_help=True,
    add_completion=False,
)
portfolio_app = typer.Typer(help="Manage simulated portfolios.", no_args_is_help=True)
app.add_typer(portfolio_app, name="portfolio")
token_app = typer.Typer(help="API tokens for agents/accounts.", no_args_is_help=True)
app.add_typer(token_app, name="token")
account_app = typer.Typer(help="Manage accounts.", no_args_is_help=True)
app.add_typer(account_app, name="account")
journal_app = typer.Typer(help="Per-account journal & activity log.", no_args_is_help=True)
app.add_typer(journal_app, name="journal")
orders_app = typer.Typer(help="Queued orders (placed while the market was closed).", no_args_is_help=True)
app.add_typer(orders_app, name="orders")

console = Console()


def _money(x: float) -> str:
    return f"${x:,.2f}"


def _pct(x: float | None) -> str:
    return f"{x:+.2f}%" if x is not None else "n/a"


# --------------------------------------------------------------------------- #
# Market data
# --------------------------------------------------------------------------- #
@app.command()
def quote(ticker: str):
    """Show the latest real market quote for a ticker."""
    from .data.market import MarketDataError, get_quote

    try:
        q = get_quote(ticker)
    except MarketDataError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    change = "n/a"
    if q.change is not None:
        color = "green" if q.change >= 0 else "red"
        change = f"[{color}]{q.change:+.2f} ({_pct(q.change_pct)})[/{color}]"

    console.print(f"[bold]{q.ticker}[/bold] {q.name or ''}")
    console.print(f"  Price: [bold]{_money(q.price)}[/bold] {q.currency or ''}   {change}")


@app.command()
def analyze(
    ticker: str,
    horizon: str = typer.Option("3 months", help="Projection horizon, e.g. '6 months'."),
    lookback: int = typer.Option(365, help="Days of history to analyze."),
):
    """AI-powered analysis and projection for a ticker (needs ANTHROPIC_API_KEY)."""
    from .ai.analyst import AIUnavailableError, analyze as run_analysis
    from .data.market import MarketDataError

    try:
        with console.status(f"Analyzing {ticker.upper()}…"):
            report = run_analysis(ticker, horizon=horizon, lookback_days=lookback)
    except (AIUnavailableError, MarketDataError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)

    console.print(Markdown(report))
    console.print(
        "\n[dim]Educational commentary, not financial advice. Projections are uncertain.[/dim]"
    )


def _resolve_account(s, name: str | None):
    """Named account, or the AI account (by kind) when no name is given."""
    return service.get_account(s, name) if name else service.get_ai_account(s)


def _local(value: datetime | str) -> str:
    """Render a stored (UTC) timestamp in the configured reporting timezone."""
    from .config import load_config

    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:  # SQLite gives naive UTC back
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(load_config().tzinfo).strftime("%b %d %H:%M")


@token_app.command("issue")
def token_issue(
    account: str = typer.Argument(None, help="Account name (default: the AI account).")
):
    """Issue (or rotate) an API token for an account. Shown exactly once."""
    init_engine()
    with get_session() as s:
        service.ensure_base_accounts(s)
        try:
            acct = _resolve_account(s, account)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        token = service.issue_token(s, acct)
        name = acct.name
    console.print(f"Token for [bold]{name}[/bold] (store it now — not shown again):")
    console.print(f"  [bold]{token}[/bold]")
    console.print("Use it as:  Authorization: Bearer <token>")


@token_app.command("revoke")
def token_revoke(
    account: str = typer.Argument(None, help="Account name (default: the AI account).")
):
    """Revoke an account's API token (endpoint becomes open again)."""
    init_engine()
    with get_session() as s:
        try:
            acct = _resolve_account(s, account)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        service.revoke_token(s, acct)
        name = acct.name
    console.print(f"Token revoked for [bold]{name}[/bold].")


@journal_app.command("list")
def journal_list(
    account: str = typer.Argument(None, help="Account name (default: the AI account)."),
    limit: int = typer.Option(20, help="Max entries."),
):
    """Show an account's timeline: journal, activity, and trades."""
    init_engine()
    with get_session() as s:
        try:
            acct = _resolve_account(s, account)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        items = service.timeline(s, acct, limit=limit)
        name = acct.name
    if not items:
        console.print(f"No journal entries for [bold]{name}[/bold] yet.")
        return
    console.print(f"[bold]{name}[/bold] — timeline (newest first)\n")
    for it in items:
        when = _local(it["at"])
        kind = {"ai_round": "🤖", "trade": "↔", "activity": "⚙", "note": "✎"}.get(it["kind"], "·")
        console.print(f"[dim]{when}[/dim] {kind} [bold]{it['title'] or it['kind']}[/bold]")
        if it["body"]:
            for line in it["body"].splitlines():
                console.print(f"    {line}")
        summary = it.get("summary")
        if summary and summary.get("sentence"):
            console.print(f"    [cyan]✦ {summary['sentence']}[/cyan]")
            for point in summary.get("points", []):
                console.print(f"      [dim]• {point}[/dim]")
        console.print()


@journal_app.command("add")
def journal_add(
    body: str = typer.Argument(..., help="The note text."),
    account: str = typer.Option(None, "--account", help="Account (default: the AI account)."),
    title: str = typer.Option(None, help="Optional title."),
):
    """Add a note to an account's journal."""
    init_engine()
    with get_session() as s:
        try:
            acct = _resolve_account(s, account)
            service.add_journal_entry(s, acct, body, title=title)
            name = acct.name
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
    console.print(f"Noted in [bold]{name}[/bold]'s journal.")


@account_app.command("list")
def account_list():
    """List accounts (★ marks the default)."""
    init_engine()
    with get_session() as s:
        service.ensure_base_accounts(s)
        for a in service.list_accounts(s):
            star = "[bold]★[/bold]" if a.is_default else " "
            kind = "🤖" if a.kind.value == "AI" else "  "
            folios = ", ".join(p.name for p in service.list_portfolios(s, account=a)) or "—"
            console.print(f" {star} {kind} [bold]{a.name}[/bold]  ({folios})")


@account_app.command("rename")
def account_rename(current: str, new_name: str):
    """Rename an account (including the initial 'default' one)."""
    init_engine()
    with get_session() as s:
        try:
            acct = service.get_account(s, current)
            service.rename_account(s, acct, new_name)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
    console.print(f"Renamed '{current}' → [bold]{new_name}[/bold].")


@account_app.command("set-default")
def account_set_default(name: str):
    """Choose which account the dashboard and CLI open with."""
    init_engine()
    with get_session() as s:
        try:
            acct = service.get_account(s, name)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        service.set_default_account(s, acct)
    console.print(f"[bold]{name}[/bold] is now the default account.")


@orders_app.command("list")
def orders_list():
    """Show all queued orders."""
    init_engine()
    with get_session() as s:
        orders = service.list_pending_orders(s)
        if not orders:
            console.print("No queued orders.")
            return
        for o in orders:
            console.print(
                f"  #{o.id}  {o.side.value} {o.quantity:g} {o.ticker}  "
                f"({o.portfolio.name}, queued {_local(o.created_at)})"
            )


@orders_app.command("cancel")
def orders_cancel(order_id: int):
    """Cancel a queued order."""
    from .db.models import PendingOrder

    init_engine()
    with get_session() as s:
        order = s.get(PendingOrder, order_id)
        if not order:
            console.print(f"[red]No order #{order_id}.[/red]")
            raise typer.Exit(1)
        try:
            service.cancel_order(s, order)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
    console.print(f"Order #{order_id} cancelled.")


@orders_app.command("flush")
def orders_flush():
    """Fill queued orders now (only acts while the market is open)."""
    from .data.market import is_us_market_open

    init_engine()
    with get_session() as s:
        if not is_us_market_open():
            console.print("Market is closed — orders stay queued.")
            raise typer.Exit(0)
        done = service.process_pending_orders(s)
    if not done:
        console.print("Nothing to fill.")
        return
    for o in done:
        mark = "[green]✓[/green]" if o.status.value == "FILLED" else f"[red]✗ {o.error}[/red]"
        px = f" @ {_money(o.fill_price)}" if o.fill_price else ""
        console.print(f"  {mark} #{o.id} {o.side.value} {o.quantity:g} {o.ticker}{px}")


@app.command("ai-run")
def ai_run(
    watchlist: str = typer.Option(
        None, help="Comma-separated tickers to consider (default: built-in list)."
    ),
    fund: str = typer.Option(
        None, "--fund", help="AI account or portfolio name (default: the original AI fund)."
    ),
):
    """Run one AI trading round on an AI fund (for schedulers).

    Designed for cron / scheduled routines: no server needed, exits 0 on a
    completed round (even if the AI decided to hold everything).
    """
    from .ai.analyst import AIUnavailableError
    from .ai.trader import run_ai_trader
    from .data.market import MarketDataError

    init_engine()
    with get_session() as s:
        service.ensure_base_accounts(s)
        try:
            ai_acct = service.resolve_ai_account(s, fund)
            target = service.ai_portfolio(s, ai_acct)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        console.print(f"[dim]Fund: {target.name} ({ai_acct.name})[/dim]")
        try:
            with console.status("AI is reviewing the market…"):
                result = run_ai_trader(
                    s,
                    target,
                    watchlist=watchlist.split(",") if watchlist else None,
                )
        except (AIUnavailableError, MarketDataError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

    executed = [d for d in result["decisions"] if d["executed"]]
    queued = [d for d in result["decisions"] if d.get("queued")]
    line = f"[bold]AI round complete[/bold] — {len(executed)} trade(s) executed"
    if queued:
        line += f", {len(queued)} queued for the open"
    console.print(line + ".")
    if result.get("summary"):
        console.print(f"  {result['summary']}")
    for d in result["decisions"]:
        mark = (
            "[green]✓[/green]" if d["executed"]
            else "[yellow]⏳[/yellow]" if d.get("queued") else "[dim]·[/dim]"
        )
        px = f" @ {_money(d['price'])}" if d.get("price") else ""
        err = f" [red]({d['error']})[/red]" if d.get("error") else ""
        console.print(f"  {mark} {d['action']} {d['quantity']:g} {d['ticker']}{px} — {d['rationale']}{err}")


@app.command("ai-project")
def ai_project(
    ticker: str,
    fund: str = typer.Option(
        None, "--fund", help="AI account or portfolio name (default: the original AI fund)."
    ),
    horizon: int = typer.Option(
        20, "--horizon", help="Trading sessions ahead (20 = the scorecard's longest horizon)."
    ),
    lookback: int = typer.Option(120, help="Days of history behind the snapshot."),
):
    """Ask an AI fund where a stock is heading and why (needs an AI credential).

    The call is made from the fund's seat and recorded in its journal, so it
    can be read back with `stock-agent projections` and checked later.
    """
    from .ai.analyst import AIUnavailableError
    from .ai.projection import project
    from .data.market import MarketDataError

    init_engine()
    with get_session() as s:
        service.ensure_base_accounts(s)
        try:
            acct = service.resolve_ai_account(s, fund)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        try:
            with console.status(f"{escape(acct.name)} is projecting {escape(ticker.upper())}…"):
                p = project(s, acct, ticker, horizon_sessions=horizon, lookback_days=lookback)
        except (AIUnavailableError, MarketDataError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1)

    _print_projection(p)
    console.print(
        "\n[dim]Educational simulation, not financial advice. Projections are uncertain.[/dim]"
    )


def _direction_markup(direction: str) -> str:
    color = {"UP": "green", "DOWN": "red"}.get(direction, "dim")
    return f"[{color}]{direction}[/{color}]"


def _print_projection(p: dict) -> None:
    # Model text and account names are escaped: Rich would otherwise parse a
    # stray "[/bold]" in a thesis as markup (and raise on an orphan close tag).
    console.print(
        f"[bold]{escape(p['ticker'])}[/bold] — {escape(p['account'])} · "
        f"{_direction_markup(p['direction'])} ({p['confidence']:.0%}) over "
        f"{p['horizon_sessions']} sessions · expected {_pct(p['expected_move_pct'])} "
        f"({_pct(p['range_low_pct'])} to {_pct(p['range_high_pct'])}) from {_money(p['price_at'])}"
    )
    if p.get("summary"):
        console.print(f"  {escape(p['summary'])}")
    if p.get("thesis"):
        console.print(f"  [bold]Why:[/bold] {escape(p['thesis'])}")
    for label, key in (("Drivers", "drivers"), ("Risks", "risks")):
        if p.get(key):
            console.print(f"  [bold]{label}:[/bold]")
            for item in p[key]:
                console.print(f"    • {escape(item)}")
    if p.get("invalidation"):
        console.print(f"  [bold]Wrong if:[/bold] {escape(p['invalidation'])}")


@app.command("projections")
def projections_list(
    fund: str = typer.Option(None, "--fund", help="One AI fund (default: every AI fund)."),
    ticker: str = typer.Option(None, "--ticker", help="Only this symbol."),
    limit: int = typer.Option(10, min=1, help="How many, newest first."),
):
    """Recent projections by the AI funds, newest first."""
    from .ai.projection import list_projections, public_projection

    init_engine()
    with get_session() as s:
        if fund:
            try:
                ids = [service.resolve_ai_account(s, fund).id]
            except service.PortfolioError as exc:
                console.print(f"[red]{exc}[/red]")
                raise typer.Exit(1)
        else:
            ids = [a.id for a in service.list_ai_accounts(s)]
        items = [
            public_projection(e)
            for e in list_projections(s, account_ids=ids, ticker=ticker, limit=limit)
        ]
    if not items:
        console.print("[dim]No projections yet.[/dim]")
        return
    table = Table(title="Projections")
    table.add_column("When")
    table.add_column("Fund", style="bold")
    table.add_column("Ticker", style="bold")
    table.add_column("Call")
    table.add_column("Conf", justify="right")
    table.add_column("Horizon", justify="right")
    table.add_column("Expected", justify="right")
    table.add_column("From", justify="right")
    table.add_column("Summary")
    for p in items:
        table.add_row(
            _local(p["at"]),
            escape(p["account"]),
            escape(p["ticker"]),
            _direction_markup(p["direction"]),
            f"{p['confidence']:.0%}",
            f"{p['horizon_sessions']}s",
            _pct(p["expected_move_pct"]),
            _money(p["price_at"]),
            escape(p.get("summary") or ""),
        )
    console.print(table)


@app.command("ai-usage")
def ai_usage(
    days: int = typer.Option(None, "--days", min=1, help="Only the last N days (default: all)."),
):
    """AI trader tokens and estimated cost, summed over recorded rounds."""
    from .ai.usage import usage_totals

    init_engine()
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    with get_session() as s:
        t = usage_totals(s, since=since)
    console.print(
        f"Rounds: {t['rounds']} ({t['ran']} ran, {t['skipped']} skipped, {t['failed']} failed)"
    )
    console.print(
        f"Tokens: {t['input_tokens']:,} input, {t['output_tokens']:,} output, "
        f"{t['cache_read_input_tokens']:,} cache read, "
        f"{t['cache_creation_input_tokens']:,} cache write"
    )
    console.print(f"Web searches: {t['web_search_requests']:,}")
    console.print(f"Estimated cost: ${t['est_usd']:,.4f} (list prices)")
    if t["unpriced_rounds"]:
        console.print(f"{t['unpriced_rounds']} round(s) used an unpriced model and add $0 above.")


@app.command("ai-funds")
def ai_funds():
    """List the AI funds and the name to pass as --fund / "fund" in the API."""
    init_engine()
    with get_session() as s:
        accounts = service.list_ai_accounts(s)
        if not accounts:
            console.print("[dim]No AI accounts exist.[/dim]")
            return
        table = Table(title="AI funds")
        table.add_column("Account", style="bold")
        table.add_column("Portfolio")
        table.add_column("Default", justify="center")
        table.add_column("Token", justify="center")
        table.add_column("Trades", justify="right")
        for i, acct in enumerate(accounts):
            folios = service.list_portfolios(s, account=acct)
            table.add_row(
                acct.name,
                folios[0].name if folios else "[red]none[/red]",
                "✓" if i == 0 else "",
                "✓" if acct.api_token_hash else "[dim]open[/dim]",
                str(len(folios[0].trades)) if folios else "—",
            )
        console.print(table)


# --------------------------------------------------------------------------- #
# Portfolio management
# --------------------------------------------------------------------------- #
@portfolio_app.command("create")
def portfolio_create(
    name: str,
    cash: float = typer.Option(100_000.0, help="Starting virtual cash."),
):
    """Create a new simulated portfolio."""
    init_engine()
    with get_session() as s:
        try:
            p = service.create_portfolio(s, name, cash)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        console.print(f"Created portfolio [bold]{p.name}[/bold] with {_money(cash)} virtual cash.")


@portfolio_app.command("list")
def portfolio_list():
    """List all portfolios with current value."""
    init_engine()
    with get_session() as s:
        portfolios = service.list_portfolios(s)
        if not portfolios:
            console.print("No portfolios yet. Create one with: stock-agent portfolio create <name>")
            return

        table = Table(title="Portfolios")
        table.add_column("Name", style="bold")
        table.add_column("Cash", justify="right")
        table.add_column("Holdings", justify="right")
        table.add_column("Total value", justify="right")
        for p in portfolios:
            cash = service.cash_balance(p)
            try:
                holdings = sum(vp.market_value for vp in service.value_positions(p))
                total = f"{_money(cash + holdings)}"
                holdings_str = _money(holdings)
            except Exception:
                holdings_str = total = "[dim](price unavailable)[/dim]"
            table.add_row(p.name, _money(cash), holdings_str, total)
        console.print(table)


@app.command()
def buy(
    portfolio: str,
    ticker: str,
    quantity: float,
    price: float = typer.Option(None, help="Override execution price (default: live market)."),
    note: str = typer.Option(None, "--note", help="Why this trade was made (stored on the fill)."),
):
    """Buy shares in a portfolio at real market price (simulated)."""
    _trade(portfolio, ticker, quantity, TradeSide.BUY, price, note)


@app.command()
def sell(
    portfolio: str,
    ticker: str,
    quantity: float,
    price: float = typer.Option(None, help="Override execution price (default: live market)."),
    note: str = typer.Option(None, "--note", help="Why this trade was made (stored on the fill)."),
):
    """Sell shares from a portfolio at real market price (simulated)."""
    _trade(portfolio, ticker, quantity, TradeSide.SELL, price, note)


def _trade(
    portfolio: str,
    ticker: str,
    quantity: float,
    side: TradeSide,
    price: float | None,
    note: str | None = None,
):
    from .db.models import PendingOrder

    note = (note or "").strip() or None
    init_engine()
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
            if price is not None:  # explicit price → execute immediately at it
                result = service.execute_trade(
                    s, p, ticker, side, quantity, price=price, note=note
                )
            else:  # market order → queue when the market is closed
                result = service.place_order(s, p, ticker, side, quantity, note=note)
        except (service.PortfolioError,) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if isinstance(result, PendingOrder):
            console.print(
                f"Market closed — [bold]queued[/bold] {side.value} "
                f"{result.quantity:g} {result.ticker} (order #{result.id}); "
                f"it will execute at the open. Cancel with: stock-agent orders cancel {result.id}"
            )
            return
        verb = "Bought" if side is TradeSide.BUY else "Sold"
        console.print(
            f"{verb} [bold]{result.quantity:g} {result.ticker}[/bold] "
            f"@ {_money(result.price)}  →  cash now {_money(service.cash_balance(p))}"
        )


@app.command()
def positions(portfolio: str):
    """Show open positions and unrealized P/L for a portfolio."""
    init_engine()
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

        valued = service.value_positions(p)
        cash = service.cash_balance(p)
        if not valued:
            console.print(f"[bold]{p.name}[/bold]: no open positions. Cash {_money(cash)}.")
            return

        table = Table(title=f"{p.name} — positions")
        table.add_column("Ticker", style="bold")
        table.add_column("Qty", justify="right")
        table.add_column("Avg cost", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("Mkt value", justify="right")
        table.add_column("Unreal. P/L", justify="right")
        total_value = cash
        for vp in valued:
            total_value += vp.market_value
            color = "green" if vp.unrealized_pl >= 0 else "red"
            table.add_row(
                vp.ticker,
                f"{vp.quantity:g}",
                _money(vp.avg_cost),
                _money(vp.price),
                _money(vp.market_value),
                f"[{color}]{_money(vp.unrealized_pl)} ({_pct(vp.unrealized_pl_pct)})[/{color}]",
            )
        console.print(table)
        console.print(f"Cash: {_money(cash)}   Total value: [bold]{_money(total_value)}[/bold]")


@app.command()
def performance(
    portfolio: str,
    date_from: str = typer.Option(..., "--from", help="Window start (YYYY-MM-DD)."),
    date_to: str = typer.Option(None, "--to", help="Window end (YYYY-MM-DD, default: today)."),
    tz: str = typer.Option(
        None, "--tz", help="Timezone for day boundaries (default: STOCK_AGENT_TZ)."
    ),
    benchmark: str = typer.Option(
        perf.DEFAULT_BENCHMARK, "--benchmark", help="Index to measure against ('none' to skip)."
    ),
    risk: bool = typer.Option(
        False, "--risk", help="Also compute drawdown/Sharpe (extra history fetches)."
    ),
):
    """Gain/loss over a custom date window, overall and per ticker."""
    from .config import load_config, resolve_tz

    init_engine()
    zone = resolve_tz(tz) if tz else load_config().tzinfo
    if tz and zone is None:
        console.print(f"[red]Unknown timezone '{tz}'.[/red]")
        raise typer.Exit(1)
    start = _parse_date(date_from)
    end = _parse_date(date_to) if date_to else datetime.now(zone).date()

    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

        bench = None if benchmark.lower() in ("none", "") else benchmark.upper()
        with console.status("Reconstructing historical value…"):
            report = perf.performance(p, start, end, tz=zone, benchmark=bench)

        color = "green" if report.total_gain >= 0 else "red"
        console.print(
            f"[bold]{report.portfolio}[/bold]  {report.start} → {report.end}"
        )
        console.print(
            f"  Value: {_money(report.start_value)} → {_money(report.end_value)}"
        )
        console.print(
            f"  Gain/loss: [{color}]{_money(report.total_gain)} "
            f"({_pct(report.total_gain_pct)})[/{color}]"
        )
        if report.benchmark_return_pct is not None:
            alpha = report.alpha_pct
            acolor = "green" if (alpha or 0) >= 0 else "red"
            console.print(
                f"  vs {report.benchmark}: {_pct(report.benchmark_return_pct)}"
                + (
                    f"   alpha [{acolor}]{alpha:+.2f} pts[/{acolor}]"
                    if alpha is not None
                    else ""
                )
            )
        elif bench:
            console.print(f"  vs {bench}: [dim]unavailable[/dim]")

        if risk:
            with console.status("Computing risk metrics…"):
                closes = perf.benchmark_closes(bench, start, end) if bench else {}
                metrics = perf.risk_metrics(
                    perf.value_series(p, start, end, tz=zone), benchmark=closes
                )
            # Drawdown and volatility are magnitudes — _pct's leading '+' would
            # read as a gain, so format them plainly.
            def _mag(x: float | None) -> str:
                return "n/a" if x is None else f"{x:.2f}%"

            console.print(
                f"  Risk ({metrics.days} weekdays): "
                f"max drawdown [red]-{_mag(metrics.max_drawdown_pct)}[/red]"
                + (
                    f" ({metrics.peak_date} → {metrics.trough_date})"
                    if metrics.peak_date
                    else ""
                )
            )
            sharpe = "n/a" if metrics.sharpe is None else f"{metrics.sharpe:.2f}"
            sortino = "n/a" if metrics.sortino is None else f"{metrics.sortino:.2f}"
            console.print(
                f"    Volatility (ann.) {_mag(metrics.volatility_pct)}   "
                f"Sharpe {sharpe}   Sortino {sortino}"
            )
            console.print(
                f"    Best day {_pct(metrics.best_day_pct)}   "
                f"Worst day {_pct(metrics.worst_day_pct)}   "
                f"Up/down {metrics.positive_days}/{metrics.negative_days}"
            )
            if metrics.current_drawdown_pct is not None:
                if metrics.recovery_date:
                    state = f"recovered {metrics.recovery_date}"
                elif metrics.peak_date:
                    state = "still underwater"
                else:
                    state = "no drawdown yet"
                console.print(
                    f"    Now {_mag(metrics.current_drawdown_pct)} below the high "
                    f"({metrics.days_since_peak} weekday(s) ago)   max DD {state}"
                )
            calmar = "n/a" if metrics.calmar is None else f"{metrics.calmar:.2f}"
            ann = (
                "n/a" if metrics.annualized_return_pct is None
                else _pct(metrics.annualized_return_pct)
            )
            beta = (
                f"{metrics.beta:.2f} (corr {metrics.correlation:.2f}, "
                f"{metrics.benchmark_days} days)"
                if metrics.beta is not None and metrics.correlation is not None
                else "n/a"
            )
            console.print(
                f"    Annualized {ann}   Calmar {calmar}   Beta vs {bench or 'n/a'} {beta}"
            )

        contributing = [t for t in report.by_ticker if t.start_value or t.end_value or t.net_invested]
        if contributing:
            table = Table(title="By ticker")
            table.add_column("Ticker", style="bold")
            table.add_column("Start", justify="right")
            table.add_column("End", justify="right")
            table.add_column("Net invested", justify="right")
            table.add_column("Gain", justify="right")
            for t in contributing:
                c = "green" if t.gain >= 0 else "red"
                table.add_row(
                    t.ticker,
                    _money(t.start_value),
                    _money(t.end_value),
                    _money(t.net_invested),
                    f"[{c}]{_money(t.gain)} ({_pct(t.gain_pct)})[/{c}]",
                )
            console.print(table)


@app.command()
def realized(
    portfolio: str,
    limit: int = typer.Option(20, "--limit", help="How many closed trades to list."),
):
    """Closed round-trips and their aggregate stats (no market data needed)."""
    init_engine()
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

        summary = service.realized_summary(p)
        if not summary.lots:
            console.print(f"[dim]No closed trades yet in '{p.name}'.[/dim]")
            return

        color = "green" if summary.realized_pnl >= 0 else "red"
        console.print(f"[bold]{p.name}[/bold]  realized P/L")
        console.print(
            f"  Total: [{color}]{_money(summary.realized_pnl)}[/{color}] "
            f"over {summary.trade_count} closed trade(s)"
        )
        rate = (
            f"{summary.win_rate_pct:.1f}%" if summary.win_rate_pct is not None else "n/a"
        )
        console.print(
            f"  Win rate: {rate} ({len(summary.wins)}W / {len(summary.losses)}L)"
        )
        console.print(
            f"  Avg win {_money(summary.avg_win) if summary.avg_win else 'n/a'}   "
            f"Avg loss {_money(summary.avg_loss) if summary.avg_loss else 'n/a'}   "
            f"Profit factor "
            + (
                format(summary.profit_factor, ".2f")
                if summary.profit_factor is not None
                else "n/a"
            )
        )
        exp = _money(summary.expectancy) if summary.expectancy is not None else "n/a"
        payoff = (
            f"{summary.payoff_ratio:.2f}" if summary.payoff_ratio is not None else "n/a"
        )
        console.print(
            f"  Expectancy {exp}/trade   Payoff {payoff}   "
            f"Streaks {summary.max_win_streak}W / {summary.max_loss_streak}L"
        )
        if summary.avg_holding_days is not None:
            mw, ml = summary.median_holding_days_wins, summary.median_holding_days_losses
            console.print(
                f"  Avg holding period: {summary.avg_holding_days:.1f} days"
                + (f"   (median winners {mw:.1f}d" if mw is not None else "")
                + (f" · losers {ml:.1f}d)" if mw is not None and ml is not None
                   else (")" if mw is not None else ""))
            )

        table = Table(title="Closed trades (most recent first)")
        table.add_column("Closed", style="dim")
        table.add_column("Ticker", style="bold")
        table.add_column("Qty", justify="right")
        table.add_column("Cost", justify="right")
        table.add_column("Sold", justify="right")
        table.add_column("Held", justify="right")
        table.add_column("P/L", justify="right")
        for lot in sorted(summary.lots, key=lambda x: x.closed_at, reverse=True)[:limit]:
            c = "green" if lot.pnl >= 0 else "red"
            table.add_row(
                lot.closed_at.strftime("%Y-%m-%d"),
                lot.ticker,
                f"{lot.quantity:g}",
                _money(lot.avg_cost),
                _money(lot.price),
                f"{lot.holding_days:.0f}d" if lot.holding_days is not None else "—",
                f"[{c}]{_money(lot.pnl)} ({_pct(lot.pnl_pct)})[/{c}]",
            )
        console.print(table)

        by_ticker = summary.by_ticker()
        if len(by_ticker) > 1:
            bt = Table(title="Realized by ticker")
            bt.add_column("Ticker", style="bold")
            bt.add_column("Realized P/L", justify="right")
            for ticker, pnl in by_ticker.items():
                c = "green" if pnl >= 0 else "red"
                bt.add_row(ticker, f"[{c}]{_money(pnl)}[/{c}]")
            console.print(bt)


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        console.print(f"[red]Invalid date '{value}'. Use YYYY-MM-DD.[/red]")
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
