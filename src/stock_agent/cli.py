"""Command-line interface for stock-agent."""

from __future__ import annotations

from datetime import date, datetime

import typer
from rich.console import Console
from rich.markdown import Markdown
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
journal_app = typer.Typer(help="Per-account journal & activity log.", no_args_is_help=True)
app.add_typer(journal_app, name="journal")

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
        when = it["at"][:16].replace("T", " ")
        kind = {"ai_round": "🤖", "trade": "↔", "activity": "⚙", "note": "✎"}.get(it["kind"], "·")
        console.print(f"[dim]{when}[/dim] {kind} [bold]{it['title'] or it['kind']}[/bold]")
        if it["body"]:
            for line in it["body"].splitlines():
                console.print(f"    {line}")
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


@app.command("ai-run")
def ai_run(
    watchlist: str = typer.Option(
        None, help="Comma-separated tickers to consider (default: built-in list)."
    ),
):
    """Run one AI trading round on the AI Trader's own fund (for schedulers).

    Designed for cron / scheduled routines: no server needed, exits 0 on a
    completed round (even if the AI decided to hold everything).
    """
    from .ai.analyst import AIUnavailableError
    from .ai.trader import run_ai_trader
    from .data.market import MarketDataError

    init_engine()
    with get_session() as s:
        service.ensure_base_accounts(s)
        ai_acct = service.get_ai_account(s)
        fund = service.list_portfolios(s, account=ai_acct)[0]
        try:
            with console.status("AI is reviewing the market…"):
                result = run_ai_trader(
                    s,
                    fund,
                    watchlist=watchlist.split(",") if watchlist else None,
                )
        except (AIUnavailableError, MarketDataError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

    executed = [d for d in result["decisions"] if d["executed"]]
    console.print(f"[bold]AI round complete[/bold] — {len(executed)} trade(s) executed.")
    if result.get("summary"):
        console.print(f"  {result['summary']}")
    for d in result["decisions"]:
        mark = "[green]✓[/green]" if d["executed"] else "[dim]·[/dim]"
        px = f" @ {_money(d['price'])}" if d.get("price") else ""
        err = f" [red]({d['error']})[/red]" if d.get("error") else ""
        console.print(f"  {mark} {d['action']} {d['quantity']:g} {d['ticker']}{px} — {d['rationale']}{err}")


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
):
    """Buy shares in a portfolio at real market price (simulated)."""
    _trade(portfolio, ticker, quantity, TradeSide.BUY, price)


@app.command()
def sell(
    portfolio: str,
    ticker: str,
    quantity: float,
    price: float = typer.Option(None, help="Override execution price (default: live market)."),
):
    """Sell shares from a portfolio at real market price (simulated)."""
    _trade(portfolio, ticker, quantity, TradeSide.SELL, price)


def _trade(portfolio: str, ticker: str, quantity: float, side: TradeSide, price: float | None):
    init_engine()
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
            trade = service.execute_trade(s, p, ticker, side, quantity, price=price)
        except (service.PortfolioError,) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        verb = "Bought" if side is TradeSide.BUY else "Sold"
        console.print(
            f"{verb} [bold]{trade.quantity:g} {trade.ticker}[/bold] "
            f"@ {_money(trade.price)}  →  cash now {_money(service.cash_balance(p))}"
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
):
    """Gain/loss over a custom date window, overall and per ticker."""
    init_engine()
    start = _parse_date(date_from)
    end = _parse_date(date_to) if date_to else date.today()

    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)

        with console.status("Reconstructing historical value…"):
            report = perf.performance(p, start, end)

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


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        console.print(f"[red]Invalid date '{value}'. Use YYYY-MM-DD.[/red]")
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
