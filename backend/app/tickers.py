"""Ticker validation and tracked-set ownership (API layer, outside app/market).

PLAN.md §6: the API layer validates every ticker before calling the market
layer, and owns the tracked set (watchlist ∪ positions).
"""

from __future__ import annotations

import re
import sqlite3

from app.market import MarketDataSource, UnknownTickerError

TICKER_RE = re.compile(r"^[A-Z.]{1,10}$")  # BRK.B is Massive's class-share form


class TickerError(ValueError):
    """str(err) is the exact `detail` text (PLAN.md §8)."""


def normalize_ticker(raw: str) -> str:
    """Strip and uppercase, then require ^[A-Z.]{1,10}$. Raises TickerError("Invalid ticker")."""
    t = raw.strip().upper() if isinstance(raw, str) else ""
    if not TICKER_RE.fullmatch(t):
        raise TickerError("Invalid ticker")
    return t


async def ensure_tracked(source: MarketDataSource, ticker: str) -> None:
    """Call before inserting a watchlist row (manual add, chat add, buy of an untracked ticker)."""
    try:
        await source.add_ticker(ticker)  # idempotent; prices the ticker on return
    except UnknownTickerError:
        raise TickerError("Unknown ticker") from None


def tracked_tickers(conn: sqlite3.Connection, user_id: str = "default") -> list[str]:
    """watchlist ∪ positions, watchlist order first. Used once at startup."""
    rows = conn.execute(
        "SELECT ticker FROM watchlist WHERE user_id = ? ORDER BY added_at", (user_id,)
    ).fetchall()
    rows += conn.execute("SELECT ticker FROM positions WHERE user_id = ?", (user_id,)).fetchall()
    return list(dict.fromkeys(r[0] for r in rows))


async def release_if_unused(
    source: MarketDataSource, conn: sqlite3.Connection, ticker: str, user_id: str = "default"
) -> None:
    """remove_ticker only when the ticker is on neither the watchlist nor in positions."""
    on_watchlist = conn.execute(
        "SELECT 1 FROM watchlist WHERE user_id = ? AND ticker = ?", (user_id, ticker)
    ).fetchone()
    held = conn.execute(
        "SELECT 1 FROM positions WHERE user_id = ? AND ticker = ?", (user_id, ticker)
    ).fetchone()
    if not on_watchlist and not held:
        await source.remove_ticker(ticker)
