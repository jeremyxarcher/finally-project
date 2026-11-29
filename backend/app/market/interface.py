"""Abstract interface for market data sources."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar


class MarketDataSource(ABC):
    """Contract shared by SimulatorDataSource and MassiveDataSource.

    A source pushes prices into a PriceCache on its own schedule. Nothing
    downstream asks the source for a price; everything reads the cache.

    Inputs are already validated, uppercase tickers (see app/tickers.py).
    The caller (watchlist/portfolio layer) owns the tracked set and decides
    when to add or remove; the source does no reference counting.

        source = create_market_data_source(cache)
        await source.start(["AAPL", "MSFT"])   # cache primed on return
        await source.add_ticker("PYPL")        # priced on return
        await source.remove_ticker("MSFT")     # evicted from cache
        await source.stop()
    """

    name: ClassVar[str]  # "simulator" | "massive" -> /api/health market_source

    @abstractmethod
    async def start(self, tickers: list[str]) -> None:
        """Put an initial price in the cache for every ticker it can price,
        then start the background task. Raises RuntimeError if called twice."""

    @abstractmethod
    async def stop(self) -> None:
        """Cancel the background task. Idempotent. No cache writes after it returns."""

    @abstractmethod
    async def add_ticker(self, ticker: str) -> None:
        """Begin tracking `ticker`; no-op if already tracked.

        On return the ticker has a cached price whenever the provider has one.
        Raises UnknownTickerError if the provider says the symbol does not exist.
        Called before start(): logs a warning and queues the ticker for start().
        """

    @abstractmethod
    async def remove_ticker(self, ticker: str) -> None:
        """Stop tracking `ticker` and evict it from the cache. No-op if not tracked."""

    @abstractmethod
    def get_tickers(self) -> list[str]:
        """Tracked tickers, in insertion order."""
