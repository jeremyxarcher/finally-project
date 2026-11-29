"""GBM market simulator: the default MarketDataSource."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import ClassVar

import numpy as np

from .cache import PriceCache
from .interface import MarketDataSource
from .seed_prices import (
    CORRELATION_GROUPS,
    CROSS_GROUP_CORR,
    DEFAULT_PARAMS,
    INTRA_FINANCE_CORR,
    INTRA_TECH_CORR,
    SEED_PRICES,
    TICKER_PARAMS,
    TSLA_CORR,
)

logger = logging.getLogger(__name__)

ERROR_LOG_EVERY = 120  # while step() keeps failing, one summary line per ~60 s at 0.5 s ticks


class GBMSimulator:
    """Correlated geometric Brownian motion. Pure maths: sync, no I/O, no cache.

        S(t+dt) = S(t) * exp((mu - sigma^2/2) * dt + sigma * sqrt(dt) * Z)

    Z is a vector of standard normals correlated by sector via a Cholesky factor.
    All randomness comes from one injected numpy Generator, so a seeded run is
    exactly reproducible.
    """

    TRADING_SECONDS_PER_YEAR = 252 * 6.5 * 3600  # 5,896,800
    DEFAULT_DT = 0.5 / TRADING_SECONDS_PER_YEAR  # ~8.48e-8: one 0.5 s tick

    def __init__(
        self,
        tickers: list[str],
        dt: float = DEFAULT_DT,
        event_probability: float = 0.001,
        rng: np.random.Generator | None = None,
    ) -> None:
        self._dt = dt
        self._sqrt_dt = math.sqrt(dt)
        self._event_prob = event_probability
        self._rng = rng if rng is not None else np.random.default_rng()
        self._tickers: list[str] = []  # order == row order of the correlation matrix
        self._prices: dict[str, float] = {}
        self._params: dict[str, dict[str, float]] = {}
        self._cholesky: np.ndarray | None = None
        for t in tickers:
            self._add_ticker_internal(t)  # batch: one Cholesky rebuild at the end
        self._rebuild_cholesky()

    # ---- public --------------------------------------------------------------

    def step(self) -> dict[str, float]:
        """Advance every ticker one tick. Returns {ticker: price}, unrounded."""
        n = len(self._tickers)
        if n == 0:
            return {}
        z = self._rng.standard_normal(n)
        if self._cholesky is not None:
            z = self._cholesky @ z
        out: dict[str, float] = {}
        for i, t in enumerate(self._tickers):
            mu, sigma = self._params[t]["mu"], self._params[t]["sigma"]
            price = self._prices[t] * math.exp(
                (mu - 0.5 * sigma * sigma) * self._dt + sigma * self._sqrt_dt * float(z[i])
            )
            if self._rng.random() < self._event_prob:
                shock = float(self._rng.uniform(0.02, 0.05)) * (
                    1.0 if self._rng.random() < 0.5 else -1.0
                )
                price *= 1.0 + shock
                logger.debug("Random event on %s: %+.1f%%", t, shock * 100)
            self._prices[t] = price
            out[t] = price
        return out

    def add_ticker(self, ticker: str) -> None:
        if ticker in self._prices:
            return
        self._add_ticker_internal(ticker)
        self._rebuild_cholesky()

    def remove_ticker(self, ticker: str) -> None:
        if ticker not in self._prices:
            return
        self._tickers.remove(ticker)
        del self._prices[ticker]
        del self._params[ticker]
        self._rebuild_cholesky()

    def get_price(self, ticker: str) -> float | None:
        return self._prices.get(ticker)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)

    # ---- internals -----------------------------------------------------------

    def _add_ticker_internal(self, ticker: str) -> None:
        if ticker in self._prices:
            return
        self._tickers.append(ticker)
        seed = SEED_PRICES.get(ticker)
        self._prices[ticker] = seed if seed is not None else float(self._rng.uniform(50.0, 300.0))
        self._params[ticker] = dict(TICKER_PARAMS.get(ticker, DEFAULT_PARAMS))  # own copy

    def _rebuild_cholesky(self) -> None:
        n = len(self._tickers)
        if n <= 1:
            self._cholesky = None
            return
        corr = np.eye(n)
        for i in range(n):
            for j in range(i + 1, n):
                corr[i, j] = corr[j, i] = self._pairwise_correlation(
                    self._tickers[i], self._tickers[j]
                )
        self._cholesky = np.linalg.cholesky(corr)

    @staticmethod
    def _pairwise_correlation(t1: str, t2: str) -> float:
        if t1 == "TSLA" or t2 == "TSLA":
            return TSLA_CORR
        tech, fin = CORRELATION_GROUPS["tech"], CORRELATION_GROUPS["finance"]
        if t1 in tech and t2 in tech:
            return INTRA_TECH_CORR
        if t1 in fin and t2 in fin:
            return INTRA_FINANCE_CORR
        return CROSS_GROUP_CORR


class SimulatorDataSource(MarketDataSource):
    """Async adapter: drives GBMSimulator every `update_interval` s and writes the cache."""

    name: ClassVar[str] = "simulator"

    def __init__(
        self,
        price_cache: PriceCache,
        update_interval: float = 0.5,
        event_probability: float = 0.001,
        dt: float | None = None,
        rng: np.random.Generator | None = None,
    ) -> None:
        self._cache = price_cache
        self._interval = update_interval
        self._event_prob = event_probability
        # Keep per-second volatility constant if the tick rate changes.
        self._dt = dt if dt is not None else update_interval / GBMSimulator.TRADING_SECONDS_PER_YEAR
        self._rng = rng
        self._sim: GBMSimulator | None = None
        self._task: asyncio.Task | None = None
        self._pending: list[str] = []  # add_ticker() calls made before start()

    async def start(self, tickers: list[str]) -> None:
        if self._sim is not None:
            raise RuntimeError("SimulatorDataSource.start() called twice")
        all_tickers = list(dict.fromkeys([*tickers, *self._pending]))
        self._pending.clear()
        self._sim = GBMSimulator(
            all_tickers, dt=self._dt, event_probability=self._event_prob, rng=self._rng
        )
        now = time.time()
        for t in all_tickers:  # prime the cache: SSE and trades work immediately
            self._cache.update(t, self._sim.get_price(t), now)
        self._task = asyncio.create_task(self._run_loop(), name="simulator-loop")
        logger.info("Simulator started with %d tickers", len(all_tickers))

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def add_ticker(self, ticker: str) -> None:
        if self._sim is None:
            logger.warning("Simulator: add_ticker(%s) before start(); queued", ticker)
            if ticker not in self._pending:
                self._pending.append(ticker)
            return
        if ticker in self._sim.get_tickers():
            return  # no spurious cache write / version bump
        self._sim.add_ticker(ticker)
        self._cache.update(ticker, self._sim.get_price(ticker))  # tradeable at once
        logger.info("Simulator: added %s", ticker)

    async def remove_ticker(self, ticker: str) -> None:
        if self._sim is not None:
            self._sim.remove_ticker(ticker)
        if ticker in self._pending:
            self._pending.remove(ticker)
        self._cache.remove(ticker)

    def get_tickers(self) -> list[str]:
        return self._sim.get_tickers() if self._sim else list(self._pending)

    async def _run_loop(self) -> None:
        assert self._sim is not None
        failures = 0  # consecutive failed steps
        while True:
            await asyncio.sleep(self._interval)  # start() already wrote tick 0
            try:
                now = time.time()  # one timestamp per tick: aligned charts
                for t, price in self._sim.step().items():
                    self._cache.update(t, price, now)
            except Exception:
                failures += 1  # never kill the loop
                if failures == 1:
                    logger.exception("Simulator step failed")
                elif failures % ERROR_LOG_EVERY == 0:
                    # A persistent fault would otherwise log a traceback every tick.
                    logger.error("Simulator step still failing (%d consecutive)", failures)
                continue
            if failures:
                logger.info("Simulator recovered after %d failed steps", failures)
                failures = 0
