"""Massive (formerly Polygon.io) REST data source.

Two modes, detected at runtime because a key's plan cannot be queried:
  snapshot  Starter and above. One get_snapshot_all() call per poll.
  eod       Free (Basic) plan, where snapshots return 403. Uses the grouped
            daily bar (whole market, one call), refreshed every eod_refresh s.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, ClassVar, Literal

from massive import RESTClient
from massive.exceptions import BadResponse
from massive.rest.models import SnapshotMarketType, TickerSnapshot

from .cache import PriceCache
from .errors import UnknownTickerError
from .interface import MarketDataSource

logger = logging.getLogger(__name__)

Mode = Literal["snapshot", "eod"]
ErrorKind = Literal["rate_limited", "unauthorized", "forbidden", "not_found", "other"]
MAX_BACKOFF = 120.0  # seconds (PLAN.md §6)


def classify_error(err: BadResponse) -> ErrorKind:
    """The SDK raises BadResponse(body_text) and drops the HTTP status,
    so classify by body text. Order matters: a 401 body can also contain
    NOT_AUTHORIZED, so test for the API-key message before "forbidden"."""
    text = str(err).lower()
    if any(s in text for s in ("maximum requests", "exceeded", "rate limit", "too many requests")):
        return "rate_limited"
    if "api key" in text:
        return "unauthorized"
    if "not_authorized" in text or "not entitled" in text or "not authorized" in text:
        return "forbidden"
    if "not_found" in text or "not found" in text:
        return "not_found"
    return "other"


def pick_price(snap: TickerSnapshot) -> float | None:
    """Best available price across plan tiers (MASSIVE_API.md §3.2)."""
    if snap.fair_market_value:  # Business
        return float(snap.fair_market_value)
    if snap.last_trade and snap.last_trade.price:  # Developer+
        return float(snap.last_trade.price)
    if snap.min and snap.min.close:  # Starter: latest minute bar
        return float(snap.min.close)
    if snap.day and snap.day.close:
        return float(snap.day.close)
    if snap.prev_day and snap.prev_day.close:  # before the open
        return float(snap.prev_day.close)
    return None


def recent_weekdays(start: date, stop_after: date | None, limit: int = 4) -> list[date]:
    """start, start-1, ... skipping Sat/Sun, newest first.

    Stops after `limit` weekdays, or once `stop_after` (inclusive) is reached.
    """
    out: list[date] = []
    d = start
    while len(out) < limit:
        if d.weekday() < 5:
            out.append(d)
        if stop_after is not None and d <= stop_after:
            break
        d -= timedelta(days=1)
    return out


class MassiveDataSource(MarketDataSource):
    name: ClassVar[str] = "massive"

    def __init__(
        self,
        api_key: str,
        price_cache: PriceCache,
        poll_interval: float = 15.0,
        eod_refresh: float = 900.0,
        client: Any | None = None,  # injectable fake for tests
    ) -> None:
        self._cache = price_cache
        self._interval = poll_interval
        self._eod_refresh = eod_refresh
        # retries=0: the SDK would otherwise retry 429s itself and burn the 5/min budget.
        self._client = client or RESTClient(
            api_key=api_key, retries=0, connect_timeout=10.0, read_timeout=10.0
        )
        self._tickers: list[str] = []
        self._task: asyncio.Task | None = None
        self._started = False
        self._mode: Mode = "snapshot"
        self._delay = poll_interval
        self._auth_logged = False
        self._eod_date: date | None = None
        self._eod_closes: dict[str, float] = {}
        self._eod_fetched_at = float("-inf")  # monotonic; -inf = never fetched

    # ---- lifecycle -----------------------------------------------------------

    async def start(self, tickers: list[str]) -> None:
        if self._started:
            raise RuntimeError("MassiveDataSource.start() called twice")
        self._started = True
        self._tickers = list(dict.fromkeys([*tickers, *self._tickers]))  # + queued adds
        await self._poll_once()  # primes the cache and detects snapshot vs EOD mode
        self._task = asyncio.create_task(self._poll_loop(), name="massive-poller")
        logger.info(
            "Massive poller started: %d tickers, mode=%s, every %.0fs",
            len(self._tickers),
            self._mode,
            self._interval,
        )

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def add_ticker(self, ticker: str) -> None:
        if ticker in self._tickers:
            return
        if not self._started:
            logger.warning("Massive: add_ticker(%s) before start(); queued", ticker)
            self._tickers.append(ticker)
            return
        try:
            price: float | None = await self._fetch_one(ticker)  # may raise UnknownTickerError
        except UnknownTickerError:
            raise
        except Exception as e:  # transient (network, 429, 5xx): track it, next poll prices it
            logger.warning("Massive: could not price %s on add (%s); next poll will", ticker, e)
            price = None
        if ticker not in self._tickers:  # re-check: a concurrent add may have won
            self._tickers.append(ticker)
        if price is not None:
            self._cache.update(ticker, price)

    async def remove_ticker(self, ticker: str) -> None:
        self._tickers = [t for t in self._tickers if t != ticker]
        self._eod_closes.pop(ticker, None)
        self._cache.remove(ticker)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)

    @property
    def mode(self) -> Mode:
        return self._mode

    # ---- polling -------------------------------------------------------------

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._delay)
            await self._poll_once()

    async def _poll_once(self) -> None:
        tickers = list(self._tickers)  # copy: add/remove may run while we wait on a thread
        if not tickers:
            return
        try:
            if self._mode == "snapshot":
                prices = await asyncio.to_thread(self._fetch_snapshots, tickers)
            else:
                prices = await self._eod_prices(tickers)
        except BadResponse as e:
            kind = classify_error(e)
            if kind == "forbidden" and self._mode == "snapshot":
                logger.warning(
                    "Massive key has no snapshot access (free plan?). "
                    "Switching to end-of-day prices."
                )
                self._mode = "eod"
                await self._poll_once()
            elif kind == "rate_limited":
                self._delay = min(self._delay * 2, MAX_BACKOFF)
                logger.warning("Massive rate limited; next poll in %.0fs", self._delay)
            elif kind == "unauthorized":
                if not self._auth_logged:
                    logger.error("Massive rejected the API key. Check MASSIVE_API_KEY.")
                    self._auth_logged = True
            else:
                logger.error("Massive poll failed: %s", e)
            return
        except Exception:
            logger.exception("Massive poll failed")
            return

        self._delay = self._interval  # success resets the backoff
        now = time.time()  # stamp with receive time (monotonic per ticker)
        current = set(self._tickers)  # skip tickers removed during the fetch
        for ticker, price in prices.items():
            if ticker in current:
                self._cache.update(ticker, price, now)
        missing = set(tickers) - prices.keys()
        if missing and (self._mode == "snapshot" or prices):
            logger.debug("Massive poll: no data for %s", sorted(missing))

    def _fetch_snapshots(self, tickers: list[str]) -> dict[str, float]:
        """Runs in a worker thread (the SDK is synchronous)."""
        snaps = self._client.get_snapshot_all(
            market_type=SnapshotMarketType.STOCKS, tickers=tickers
        )
        out: dict[str, float] = {}
        for snap in snaps or []:
            price = pick_price(snap)
            if snap.ticker and price is not None:
                out[snap.ticker] = price
        return out

    async def _eod_prices(self, tickers: list[str]) -> dict[str, float]:
        """Refresh the grouped daily bar at most once per eod_refresh; otherwise return {}.

        Returning {} leaves the cache untouched, so no SSE message is sent and the
        frontend's dot goes yellow after 60 s: correct for end-of-day data.
        """
        if time.monotonic() - self._eod_fetched_at < self._eod_refresh:
            return {}
        today = datetime.now(timezone.utc).date()  # UTC: no tzdata needed in slim images
        for d in recent_weekdays(today, stop_after=self._eod_date):
            bars = await asyncio.to_thread(self._client.get_grouped_daily_aggs, d.isoformat())
            if bars:
                self._eod_date = d
                self._eod_closes = {b.ticker: float(b.close) for b in bars if b.ticker and b.close}
                break
        self._eod_fetched_at = time.monotonic()
        return {t: self._eod_closes[t] for t in tickers if t in self._eod_closes}

    async def _fetch_one(self, ticker: str) -> float:
        """One API call to validate and price a newly added ticker."""
        if self._mode == "snapshot":
            try:
                snap = await asyncio.to_thread(
                    self._client.get_snapshot_ticker, SnapshotMarketType.STOCKS, ticker
                )
            except BadResponse as e:
                kind = classify_error(e)
                if kind == "not_found":
                    raise UnknownTickerError(ticker) from e
                if kind != "forbidden":
                    raise  # transient: add_ticker tracks it without a price
                self._mode = "eod"  # fall through to the EOD lookup
            else:
                # The SDK returns [] (not a TickerSnapshot) when the body has no "ticker" key.
                price = pick_price(snap) if isinstance(snap, TickerSnapshot) else None
                if price is None:
                    raise UnknownTickerError(ticker)
                return price
        bars = await asyncio.to_thread(self._client.get_previous_close_agg, ticker)
        if not bars or not bars[0].close:  # SDK returns a list; [] = unknown
            raise UnknownTickerError(ticker)
        close = float(bars[0].close)
        self._eod_closes[ticker] = close
        return close
