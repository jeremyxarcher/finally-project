"""Exceptions raised by the market data layer."""

from __future__ import annotations


class UnknownTickerError(ValueError):
    """The market data provider has no data for this symbol (Massive mode only)."""

    def __init__(self, ticker: str) -> None:
        super().__init__(f"Unknown ticker: {ticker}")
        self.ticker = ticker
