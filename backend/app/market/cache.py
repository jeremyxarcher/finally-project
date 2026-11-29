"""Thread-safe in-memory price cache."""

from __future__ import annotations

import time
from threading import Lock

from .models import PriceUpdate

PRICE_DECIMALS = 4  # keeps sub-dollar tickers precise (PLAN.md §6)


class PriceCache:
    """Latest price per tracked ticker.

    Writers: the active MarketDataSource (exactly one).
    Readers: SSE stream, watchlist/portfolio routes, trade engine, chat context, health.
    """

    def __init__(self) -> None:
        self._prices: dict[str, PriceUpdate] = {}
        self._lock = Lock()
        self._version = 0
        self._last_updated: float | None = None

    def update(self, ticker: str, price: float, timestamp: float | None = None) -> PriceUpdate:
        """Store a new price and return the resulting PriceUpdate.

        The first update for a ticker has previous_price == price (direction "flat").
        """
        with self._lock:
            ts = timestamp if timestamp is not None else time.time()  # 0.0 is a valid value
            price = round(float(price), PRICE_DECIMALS)
            prev = self._prices.get(ticker)
            update = PriceUpdate(
                ticker=ticker,
                price=price,
                previous_price=prev.price if prev else price,
                timestamp=ts,
            )
            self._prices[ticker] = update
            self._version += 1
            if self._last_updated is None or ts > self._last_updated:
                self._last_updated = ts
            return update

    def get(self, ticker: str) -> PriceUpdate | None:
        with self._lock:
            return self._prices.get(ticker)

    def get_price(self, ticker: str) -> float | None:
        update = self.get(ticker)
        return update.price if update else None

    def get_all(self) -> dict[str, PriceUpdate]:
        """Shallow copy; PriceUpdate is immutable, so this is safe to iterate."""
        with self._lock:
            return dict(self._prices)

    def remove(self, ticker: str) -> None:
        """Evict a ticker. Bumps the version so SSE clients drop it at once."""
        with self._lock:
            if self._prices.pop(ticker, None) is not None:
                self._version += 1

    @property
    def version(self) -> int:
        """Monotonic counter, +1 on every update and every effective remove."""
        with self._lock:
            return self._version

    @property
    def last_updated(self) -> float | None:
        """Newest timestamp ever written, or None. Reported by /api/health."""
        with self._lock:
            return self._last_updated

    def __len__(self) -> int:
        with self._lock:
            return len(self._prices)

    def __contains__(self, ticker: object) -> bool:
        with self._lock:
            return ticker in self._prices
