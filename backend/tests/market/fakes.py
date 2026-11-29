"""Fake Massive client that returns real SDK model objects (no MagicMock: REVIEW M4)."""

from __future__ import annotations

from massive.exceptions import BadResponse
from massive.rest.models import GroupedDailyAgg, PreviousCloseAgg, TickerSnapshot

FORBIDDEN = '{"status":"NOT_AUTHORIZED","message":"You are not entitled to this data. Please upgrade your plan."}'
RATE_LIMITED = '{"status":"ERROR","error":"You\'ve exceeded the maximum requests per minute."}'
BAD_KEY = '{"status":"ERROR","error":"Unknown API Key"}'
NOT_FOUND = '{"status":"NOT_FOUND","message":"Ticker not found."}'


def snapshot_json(
    ticker: str, last: float | None = None, minute: float | None = None, prev: float | None = None
) -> dict:
    """Snapshot in the docs' JSON shape. Starter plans have no lastTrade."""
    d: dict = {"ticker": ticker}
    if last is not None:
        d["lastTrade"] = {"p": last, "s": 100, "t": 1764230400123456789, "x": 10}
    if minute is not None:
        d["min"] = {
            "o": minute,
            "h": minute,
            "l": minute,
            "c": minute,
            "v": 1000,
            "t": 1764230400000,
        }
    if prev is not None:
        d["prevDay"] = {"o": prev, "h": prev, "l": prev, "c": prev, "v": 1000}
    return d


class FakeMassiveClient:
    def __init__(
        self,
        snapshots: dict[str, dict] | None = None,
        *,
        forbidden: bool = False,
        grouped: dict[str, list[dict]] | None = None,
        prev: dict[str, float] | None = None,
    ) -> None:
        self.snapshots = snapshots or {}  # ticker -> snapshot JSON
        self.forbidden = forbidden  # True = free plan (no snapshots)
        self.grouped = grouped or {}  # "YYYY-MM-DD" -> [{"T":..,"c":..}]
        self.prev = prev or {}  # ticker -> previous close
        self.raise_next: str | None = None  # body for the next call's BadResponse
        self.calls: list[tuple] = []

    def _maybe_raise(self) -> None:
        if self.raise_next:
            body, self.raise_next = self.raise_next, None
            raise BadResponse(body)

    def get_snapshot_all(self, market_type, tickers):
        self.calls.append(("snapshot_all", tuple(tickers)))
        self._maybe_raise()
        if self.forbidden:
            raise BadResponse(FORBIDDEN)
        return [TickerSnapshot.from_dict(self.snapshots[t]) for t in tickers if t in self.snapshots]

    def get_snapshot_ticker(self, market_type, ticker):
        self.calls.append(("snapshot_ticker", ticker))
        self._maybe_raise()
        if self.forbidden:
            raise BadResponse(FORBIDDEN)
        if ticker not in self.snapshots:
            raise BadResponse(NOT_FOUND)
        return TickerSnapshot.from_dict(self.snapshots[ticker])

    def get_grouped_daily_aggs(self, date):
        self.calls.append(("grouped", date))
        self._maybe_raise()
        return [GroupedDailyAgg.from_dict(b) for b in self.grouped.get(date, [])]

    def get_previous_close_agg(self, ticker):
        self.calls.append(("prev", ticker))
        self._maybe_raise()
        if ticker not in self.prev:
            return []
        return [PreviousCloseAgg.from_dict({"T": ticker, "c": self.prev[ticker]})]
