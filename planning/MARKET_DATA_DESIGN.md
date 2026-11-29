# Market Data Backend — Detailed Design

The implementation reference for FinAlly's market data layer: one interface, two sources (GBM simulator and Massive REST poller), a shared price cache, and the SSE stream. Every module in `backend/app/market/` is given here **in full**, in its target form. It folds in every market-data fix from `REVIEW.md` (C1–C10) and from `MARKET_INTERFACE.md` §8 (M1–M5).

**How this was checked.** The code below was run as a prototype against the installed `massive` 2.2.0 SDK on Python 3.12, using real SDK model objects rather than mocks. 30 tests (§12) pass, `ruff check` is clean, and a uvicorn smoke test served `/api/health`, a watchlist add and the SSE stream (§13.3). This document changes no code in `backend/`. §14 lists what changes and which existing tests must be rewritten.

| Doc | Role now |
|---|---|
| `PLAN.md` §6, §8 | Product contract. This design implements it |
| **`MARKET_DATA_DESIGN.md`** (this file) | Complete code and wiring. Use it when implementing |
| `MARKET_INTERFACE.md`, `MARKET_SIMULATOR.md` | Rationale and maths in more depth. This file is consistent with them, except for the deviations listed in §14.2 |
| `MASSIVE_API.md` | Massive endpoint, plan-tier and SDK field reference |
| `archive/MARKET_DATA_DESIGN.md` | Superseded first version (2 dp cache, Massive code that does not work) |

---

## Contents

1. [Architecture and rules](#1-architecture-and-rules)
2. [File layout](#2-file-layout)
3. [`models.py`: PriceUpdate](#3-modelspy-priceupdate)
4. [`errors.py`: UnknownTickerError](#4-errorspy-unknowntickererror)
5. [`cache.py`: PriceCache](#5-cachepy-pricecache)
6. [`interface.py`: MarketDataSource](#6-interfacepy-marketdatasource)
7. [`seed_prices.py`](#7-seed_pricespy)
8. [`simulator.py`: GBM simulator](#8-simulatorpy-gbm-simulator)
9. [`massive_client.py`: Massive poller](#9-massive_clientpy-massive-poller)
10. [`factory.py` and `__init__.py`](#10-factorypy-and-__init__py)
11. [`stream.py`: SSE endpoint](#11-streampy-sse-endpoint)
12. [Tests](#12-tests)
13. [Integration with the rest of the backend](#13-integration-with-the-rest-of-the-backend)
14. [Changes against the current code](#14-changes-against-the-current-code)
15. [Edge cases and failure behaviour](#15-edge-cases-and-failure-behaviour)
16. [Configuration](#16-configuration)

---

## 1. Architecture and rules

```
                    create_market_data_source(cache)      reads MASSIVE_API_KEY
                                  │
               ┌──────────────────┴───────────────────┐
               ▼                                      ▼
     SimulatorDataSource                      MassiveDataSource
     GBM, tick every 0.5 s                    REST poll every 15 s
     (GBMSimulator does the maths)            mode "snapshot" (paid) or "eod" (free)
               │      cache.update(ticker, price, ts)  │
               └──────────────────┬───────────────────┘
                                  ▼
                             PriceCache       latest + previous price per ticker,
                                  │           version counter, last_updated
     ┌───────────────┬────────────┼──────────────┬──────────────────┐
     ▼               ▼            ▼              ▼                  ▼
 SSE stream     GET /api/      trade engine   chat context     GET /api/health
 /api/stream/   watchlist,     (fill price)   (live prices)    (source name,
 prices         /portfolio                                      last update)
```

Rules. Each one is relied on somewhere else in the app.

1. **Producers write and consumers read.** Only the active source writes to the cache. No consumer calls the source to get a price.
2. **The market layer does not validate tickers.** `app/tickers.py` normalises and validates first (§13.2). The market layer only ever receives clean uppercase symbols.
3. **The market layer does not decide what is tracked.** The watchlist/portfolio layer owns the tracked set (watchlist ∪ positions) and calls `add_ticker` and `remove_ticker` (§13.4).
4. **When `start()` returns, the cache is primed.** **When `add_ticker()` returns, that ticker has a price**, provided the provider has one. A ticker can be traded straight after it is added.
5. **The cache holds exactly the tracked set**, so the SSE payload is "every cached ticker".
6. **Background loops never die.** Exceptions are logged and the loop carries on. Only cancellation ends a loop.

Concurrency model: a single uvicorn worker and a single event loop. The simulator's `step()`, `add_ticker()` and `remove_ticker()` all run on the loop thread and never await partway through, so the GBM state needs no lock. Massive SDK calls are synchronous and run in `asyncio.to_thread`. That is why `PriceCache` uses a `threading.Lock`, not an `asyncio.Lock`.

---

## 2. File layout

```
backend/app/
├── market/                    # this design
│   ├── __init__.py            # public API (§10)
│   ├── models.py              # PriceUpdate (unchanged)
│   ├── errors.py              # UnknownTickerError (new)
│   ├── cache.py               # PriceCache
│   ├── interface.py           # MarketDataSource ABC
│   ├── seed_prices.py         # data only (unchanged)
│   ├── simulator.py           # GBMSimulator + SimulatorDataSource
│   ├── massive_client.py      # MassiveDataSource
│   ├── factory.py             # create_market_data_source
│   └── stream.py              # create_stream_router (SSE)
└── tickers.py                 # API-layer validation + tracked-set helpers (§13.2)
```

The rest of the backend imports only from `app.market`, never from its submodules. Tests may import submodules.

---

## 3. `models.py`: PriceUpdate

Unchanged from the current code. This is the only type that leaves the market layer.

```python
"""Data models for market data."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class PriceUpdate:
    """Immutable snapshot of a single ticker's price at a point in time."""

    ticker: str
    price: float
    previous_price: float
    timestamp: float = field(default_factory=time.time)  # Unix seconds

    @property
    def change(self) -> float:
        """Absolute price change from previous update."""
        return round(self.price - self.previous_price, 4)

    @property
    def change_percent(self) -> float:
        """Percentage change from previous update."""
        if self.previous_price == 0:
            return 0.0
        return round((self.price - self.previous_price) / self.previous_price * 100, 4)

    @property
    def direction(self) -> str:
        """'up', 'down', or 'flat'."""
        if self.price > self.previous_price:
            return "up"
        elif self.price < self.previous_price:
            return "down"
        return "flat"

    def to_dict(self) -> dict:
        """Serialize for JSON / SSE transmission."""
        return {
            "ticker": self.ticker,
            "price": self.price,
            "previous_price": self.previous_price,
            "timestamp": self.timestamp,
            "change": self.change,
            "change_percent": self.change_percent,
            "direction": self.direction,
        }
```

- `change` and `change_percent` are relative to the **previous tick**, not the previous close (PLAN.md §6).
- `timestamp` is the time FinAlly **received** the price: the simulator tick time, or the Massive poll time. It is not the exchange trade time. This keeps each ticker's timestamps increasing, which Lightweight Charts needs, and gives both sources the same meaning.
- The `timestamp` default factory is never used by the cache, which always passes a timestamp. It only exists for convenience in tests.

Example: `PriceUpdate("AAPL", 190.12, 190.05, 1764230400.5).to_dict()` gives

```json
{"ticker": "AAPL", "price": 190.12, "previous_price": 190.05, "timestamp": 1764230400.5,
 "change": 0.07, "change_percent": 0.0368, "direction": "up"}
```

---

## 4. `errors.py`: UnknownTickerError

```python
"""Exceptions raised by the market data layer."""

from __future__ import annotations


class UnknownTickerError(ValueError):
    """The market data provider has no data for this symbol (Massive mode only)."""

    def __init__(self, ticker: str) -> None:
        super().__init__(f"Unknown ticker: {ticker}")
        self.ticker = ticker
```

Only `MassiveDataSource.add_ticker` raises it. The simulator accepts any symbol. `app/tickers.py` turns it into the 400 detail `"Unknown ticker"` (§13.2).

---

## 5. `cache.py`: PriceCache

```python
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
```

What changed and why:

| Change | Reason |
|---|---|
| `round(price, 4)` instead of 2 dp | A 2 dp cache turns `0.004` into `0.0`. Simulator ticks are about one cent, so 2 dp also makes many ticks `flat` (REVIEW C2, C10) |
| `timestamp if timestamp is not None` | `timestamp or time.time()` treated `0.0` as missing (C6) |
| `remove()` bumps `version` | Without it, a removed ticker stays in every client's last payload until the next tick. On Massive that can be 15 s or more |
| `last_updated` property | `/api/health` reports it. In Massive mode it is the last successful poll time, so it stops moving when polls fail |
| `version` read under the lock | Consistent with the rest of the class, and safe on free-threaded Python |

Example:

```python
cache = PriceCache()
cache.update("AAPL", 190.123456)        # PriceUpdate(price=190.1235, previous_price=190.1235, direction="flat")
cache.update("AAPL", 190.2)             # previous_price=190.1235, direction="up"
cache.get_price("AAPL")                 # 190.2
cache.version                           # 2
cache.remove("AAPL"); cache.version     # 3
cache.remove("AAPL"); cache.version     # 3  (nothing removed: no bump)
```

---

## 6. `interface.py`: MarketDataSource

```python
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
```

Contract summary (both sources):

| Method | Guarantee |
|---|---|
| `start(tickers)` | Cache primed on return. `RuntimeError` on a second call. Tickers queued by an earlier `add_ticker` are included |
| `stop()` | Idempotent. Nothing is written to the cache after it returns |
| `add_ticker(t)` | No-op if already tracked. Priced on return if the provider has a price. `UnknownTickerError` (Massive only) means the ticker is **not** tracked |
| `remove_ticker(t)` | Evicts `t` from the source and the cache (and bumps the version). No-op if `t` is not tracked |
| `get_tickers()` | Insertion order. A copy |
| `name` | `"simulator"` or `"massive"` |

---

## 7. `seed_prices.py`

Unchanged. Data only.

```python
"""Seed prices and per-ticker parameters for the market simulator."""

# Realistic starting prices for the default watchlist (as of project creation)
SEED_PRICES: dict[str, float] = {
    "AAPL": 190.00,
    "GOOGL": 175.00,
    "MSFT": 420.00,
    "AMZN": 185.00,
    "TSLA": 250.00,
    "NVDA": 800.00,
    "META": 500.00,
    "JPM": 195.00,
    "V": 280.00,
    "NFLX": 600.00,
}

# Per-ticker GBM parameters
# sigma: annualized volatility (higher = more price movement)
# mu: annualized drift / expected return
TICKER_PARAMS: dict[str, dict[str, float]] = {
    "AAPL": {"sigma": 0.22, "mu": 0.05},
    "GOOGL": {"sigma": 0.25, "mu": 0.05},
    "MSFT": {"sigma": 0.20, "mu": 0.05},
    "AMZN": {"sigma": 0.28, "mu": 0.05},
    "TSLA": {"sigma": 0.50, "mu": 0.03},  # High volatility
    "NVDA": {"sigma": 0.40, "mu": 0.08},  # High volatility, strong drift
    "META": {"sigma": 0.30, "mu": 0.05},
    "JPM": {"sigma": 0.18, "mu": 0.04},  # Low volatility (bank)
    "V": {"sigma": 0.17, "mu": 0.04},  # Low volatility (payments)
    "NFLX": {"sigma": 0.35, "mu": 0.05},
}

# Default parameters for tickers not in the list above (dynamically added)
DEFAULT_PARAMS: dict[str, float] = {"sigma": 0.25, "mu": 0.05}

# Correlation groups for the simulator's Cholesky decomposition
# Tickers in the same group have higher intra-group correlation
CORRELATION_GROUPS: dict[str, set[str]] = {
    "tech": {"AAPL", "GOOGL", "MSFT", "AMZN", "META", "NVDA", "NFLX"},
    "finance": {"JPM", "V"},
}

# Correlation coefficients
INTRA_TECH_CORR = 0.6  # Tech stocks move together
INTRA_FINANCE_CORR = 0.5  # Finance stocks move together
CROSS_GROUP_CORR = 0.3  # Between sectors / unknown tickers
TSLA_CORR = 0.3  # TSLA does its own thing
```

The correlation matrix stays positive-definite at any watchlist size (every off-diagonal value is ≤ 0.6, and the groups are blocks). A test checks this with the 10 defaults plus 60 unknown tickers (§12.4). If you add groups or larger correlations, keep that test.

---

## 8. `simulator.py`: GBM simulator

Two layers, kept apart on purpose:
- `GBMSimulator` does the maths only. It is synchronous and does no I/O, so it can be tested without an event loop.
- `SimulatorDataSource` is the async adapter. It owns the task, the cache writes and the logging, and contains no maths.

The model, per tick and per ticker:

```
S(t+dt) = S(t) · exp((μ − σ²/2)·dt + σ·√dt·Z)        Z = L · N(0, I), where C = L·Lᵀ (sector correlations)
then, with probability 0.001:   S ← S · (1 ± U(0.02, 0.05))
dt = 0.5 s / (252 × 6.5 × 3600 s) ≈ 8.48e-8
```

A one-tick move is about σ·√dt ≈ 0.005–0.015% of the price (one cent on AAPL). With 10 tickers there is one shock about every 50 s somewhere on the board. See `MARKET_SIMULATOR.md` §2 for the full table and the reasoning.

```python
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
        while True:
            await asyncio.sleep(self._interval)  # start() already wrote tick 0
            try:
                now = time.time()  # one timestamp per tick: aligned charts
                for t, price in self._sim.step().items():
                    self._cache.update(t, price, now)
            except Exception:
                logger.exception("Simulator step failed")  # never kill the loop
```

Decisions in this code:
- **One injected `np.random.Generator`** provides all the randomness: normals, event coin flips, shock sizes and unknown-ticker seeds. The current code mixes `np.random` with `random`, so no run can be reproduced. With `rng=np.random.default_rng(42)`, a path can be asserted exactly.
- **`step()` returns unrounded floats.** The cache rounds to 4 dp.
- **`dt` follows `update_interval`** unless it is set explicitly. Changing the tick rate (for example 0.01 s in tests) therefore does not change the volatility per second.
- **The loop sleeps first**, because `start()` already wrote tick 0. One `now` per tick gives every ticker in a payload the same timestamp.
- **`add_ticker` returns early if the ticker is already tracked**, so it causes no spurious version bump. **Before `start()`**, it warns and queues (REVIEW C7). `start()` twice raises `RuntimeError` (C8).
- `dict(TICKER_PARAMS.get(...))` gives each ticker its own parameter dict. The current code shares the module-level dict for known tickers.
- Do **not** move `step()` into `asyncio.to_thread`. It takes microseconds, and in a thread it would race with `add_ticker` and `remove_ticker`.

Example:

```python
cache = PriceCache()
sim = SimulatorDataSource(cache, rng=np.random.default_rng(0))
await sim.start(["AAPL", "MSFT"])
cache.get_price("AAPL")          # 190.0  (seed, direction "flat")
await sim.add_ticker("PYPL")     # random seed in [50, 300), priced now
await asyncio.sleep(1.1)         # ~2 ticks
cache.get("AAPL").direction      # "up" | "down"
await sim.stop()
```

---

## 9. `massive_client.py`: Massive poller

### 9.1 Behaviour

The plan a key belongs to cannot be queried, so the source finds out at runtime (`MASSIVE_API.md` §2):

```
start(tickers)
 └─ _poll_once()  →  get_snapshot_all(tickers)
      ├─ OK                  mode = "snapshot"   every poll: 1 × get_snapshot_all          (Starter+)
      └─ 403 not entitled    mode = "eod"        get_grouped_daily_aggs(latest weekday),
                                                 at most once per eod_refresh (15 min)     (free plan)

add_ticker(t)   one call, price cached at once
 ├─ snapshot:  get_snapshot_ticker(t)    404 / no price fields → UnknownTickerError
 │                                      403 → switch to eod and use the line below
 └─ eod:       get_previous_close_agg(t) []                    → UnknownTickerError
     a transient failure (network, 429, 5xx) → ticker tracked without a price; the next poll prices it

poll errors (BadResponse classified by body text, since the SDK drops the HTTP status)
 ├─ rate_limited  delay ×2 per failure, cap 120 s; reset to poll_interval after a success
 ├─ unauthorized  ERROR logged once; keep the normal interval
 └─ other         ERROR logged; retry at the current delay
```

Choosing the price from a snapshot: `fmv` (Business) → `last_trade.price` (Developer+) → `min.close` (Starter) → `day.close` → `prev_day.close` (before the open).

### 9.2 Code

```python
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
```

### 9.3 Notes

- **Bugs in the current code (M1–M3).** The current code reads `snap.last_trade.timestamp`, but the SDK's `LastTrade` has `sip_timestamp` and no `timestamp`. It also divides a nanosecond value by 1000, and it only reads `last_trade`, which Starter plans do not return. So **Massive mode produces no prices today**. The current tests miss this because they use `MagicMock` snapshots. The fakes in §12.1 build real `TickerSnapshot` objects.
- **`retries=0` (M5).** The SDK retries 429s three times by default, which on the free tier uses 4 of the 5 calls per minute on a single poll.
- **Order in `classify_error`.** It checks the "API key" text before "not authorized", so a 401 body that contains `NOT_AUTHORIZED` is not mistaken for "plan not entitled". If it were, the source would switch to EOD mode on a bad key. A test covers this.
- **`get_snapshot_ticker` can return `[]`** instead of raising: the SDK does this when the body has no `ticker` key. That is why the code checks `isinstance(snap, TickerSnapshot)`.
- **EOD mode is quiet by design.** Polls that are not due for a refresh return `{}` and do not touch the cache. No SSE message is sent, so the frontend's dot turns yellow after 60 s. PLAN.md §2 defines that state as "stale prices", which is accurate for end-of-day data. The heartbeat comments (§11) keep the connection open meanwhile.
- **Dates use UTC and walk back over weekdays** (at most 4 tries, stopping at the last known good date), so the slim image does not need `tzdata`. A holiday or an unpublished day costs one extra call.
- **`start()` never raises because of the network.** If nothing can be priced (network down, bad key), the app still starts. `/api/health` shows `last_price_update: null` and trades return "no price yet, retry".
- **Concurrent `add_ticker` calls for the same symbol** can both await the fetch. The membership check after the await stops the ticker being appended twice.

### 9.4 API budget on the free tier (5 calls/min)

| Event | Calls |
|---|---|
| `start()`: snapshot probe (403) plus the first grouped bar | 1 + 1 (+1 per holiday or unpublished day, at most 4) |
| Each EOD refresh (every 15 min) | 1–2 |
| Each poll between refreshes | 0 |
| Each new ticker (`get_previous_close_agg`) | 1 |

On Starter or above at `poll_interval=15`, the cost is 4 calls/min plus 1 per added ticker.

---

## 10. `factory.py` and `__init__.py`

```python
"""Pick the market data source from the environment."""

from __future__ import annotations

import logging
import os

from .cache import PriceCache
from .interface import MarketDataSource
from .massive_client import MassiveDataSource
from .simulator import SimulatorDataSource

logger = logging.getLogger(__name__)


def create_market_data_source(price_cache: PriceCache) -> MarketDataSource:
    """MASSIVE_API_KEY set and non-empty -> MassiveDataSource, else SimulatorDataSource.

    Returns an unstarted source; the caller must `await source.start(tickers)`.
    Load .env (python-dotenv) before calling this.
    """
    api_key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if api_key:
        logger.info("Market data source: Massive API")
        return MassiveDataSource(api_key=api_key, price_cache=price_cache)
    logger.info("Market data source: GBM simulator")
    return SimulatorDataSource(price_cache=price_cache)
```

```python
"""Market data subsystem for FinAlly. Import from here, not from submodules."""

from .cache import PriceCache
from .errors import UnknownTickerError
from .factory import create_market_data_source
from .interface import MarketDataSource
from .models import PriceUpdate
from .stream import create_stream_router

__all__ = [
    "MarketDataSource",
    "PriceCache",
    "PriceUpdate",
    "UnknownTickerError",
    "create_market_data_source",
    "create_stream_router",
]
```

`.env` must be loaded before the factory runs. Do this once, at import time in `app/main.py` (§13.1).

---

## 11. `stream.py`: SSE endpoint

```python
"""SSE endpoint: GET /api/stream/prices."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from .cache import PriceCache

logger = logging.getLogger(__name__)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",  # disable proxy buffering (nginx, App Runner)
}


def create_stream_router(
    price_cache: PriceCache, interval: float = 0.5, heartbeat: float = 15.0
) -> APIRouter:
    """Build a fresh router per call (no module-level state; REVIEW.md C1)."""
    router = APIRouter(prefix="/api/stream", tags=["streaming"])

    @router.get("/prices")
    async def stream_prices(request: Request) -> StreamingResponse:
        return StreamingResponse(
            _generate_events(price_cache, request, interval, heartbeat),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )

    return router


def format_prices_event(price_cache: PriceCache) -> str:
    """One SSE message: a JSON map of every cached (= tracked) ticker."""
    data = {t: u.to_dict() for t, u in price_cache.get_all().items()}
    return f"data: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _generate_events(
    price_cache: PriceCache,
    request: Request,
    interval: float = 0.5,
    heartbeat: float = 15.0,
) -> AsyncGenerator[str, None]:
    yield "retry: 1000\n\n"  # EventSource reconnect delay
    client = request.client.host if request.client else "unknown"
    logger.info("SSE client connected: %s", client)
    last_version = -1  # forces an immediate first message with the current state
    last_sent = time.monotonic()
    try:
        while not await request.is_disconnected():
            version = price_cache.version
            if version != last_version:
                last_version = version
                yield format_prices_event(price_cache)  # sent even if {} (last ticker removed)
                last_sent = time.monotonic()
            elif time.monotonic() - last_sent >= heartbeat:
                # Comment line: keeps idle connections open through proxies,
                # but does NOT fire onmessage, so the stale (yellow) dot still works.
                yield ": ping\n\n"
                last_sent = time.monotonic()
            await asyncio.sleep(interval)
        logger.info("SSE client disconnected: %s", client)
    except asyncio.CancelledError:
        logger.info("SSE stream cancelled: %s", client)
        raise  # REVIEW.md C5: never swallow cancellation
```

Wire format (one `data:` line per change, as a JSON map with every tracked ticker):

```
retry: 1000

data: {"AAPL":{"ticker":"AAPL","price":189.9817,"previous_price":189.9919,"timestamp":1795925515.919,"change":-0.0102,"change_percent":-0.0054,"direction":"down"},"MSFT":{...}}

data: {...}

: ping
```

Decisions:
- **A new router on every call** (REVIEW C1). The current module-level router gains a duplicate route each time the factory is called.
- **Push on every version change.** The simulator changes the version every tick, so in practice there is a message every 0.5 s. Massive changes it once per poll. A new client gets the current state immediately, because `last_version` starts at −1.
- **`{}` is sent** when the last ticker is removed. The current code skips empty payloads, so clients kept showing the removed ticker.
- **The `: ping` heartbeat** is sent after 15 s with no message. It keeps proxies (App Runner, nginx) from closing an idle stream in EOD mode. It is an SSE comment, so `onmessage` does not fire and the 60 s staleness rule on the frontend still works.
- **`CancelledError` is re-raised** after logging (REVIEW C5).

Frontend side, for reference (implemented by the frontend agent):

```ts
const es = new EventSource("/api/stream/prices");
es.onmessage = (e) => {
  const prices: Record<string, PriceUpdate> = JSON.parse(e.data);   // full state each time
  // flash on direction, append price to the per-ticker buffer (cap 1,000), mark lastMessageAt
};
```

---

## 12. Tests

Put these in `backend/tests/market/`. They use `asyncio_mode = "auto"`, which is already set in `pyproject.toml`.

### 12.1 `fakes.py`: a fake Massive client built from real SDK models

```python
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
```

The body strings are representative. Confirm the exact 404 body for an unknown symbol with a live key the first time you test (`MASSIVE_API.md` §3.3). The classifier matches on substrings, so small wording differences do not matter.

### 12.2 `test_contract.py`: the same tests against both sources

```python
"""Contract tests run against BOTH sources."""

import asyncio

import numpy as np
import pytest

from app.market import PriceCache
from app.market.massive_client import MassiveDataSource
from app.market.simulator import SimulatorDataSource

from .fakes import FakeMassiveClient, snapshot_json

TICKERS = ["AAPL", "MSFT", "PYPL"]


def make_simulator(cache):
    return SimulatorDataSource(
        cache, update_interval=0.01, event_probability=0.0, rng=np.random.default_rng(42)
    )


def make_massive(cache):
    fake = FakeMassiveClient({t: snapshot_json(t, last=100.0 + i) for i, t in enumerate(TICKERS)})
    return MassiveDataSource("test-key", cache, poll_interval=0.01, client=fake)


@pytest.fixture(params=[make_simulator, make_massive], ids=["simulator", "massive"])
async def source_and_cache(request):
    cache = PriceCache()
    source = request.param(cache)
    yield source, cache
    await source.stop()


async def test_start_primes_cache(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL", "MSFT"])
    assert cache.get_price("AAPL") is not None and cache.get_price("MSFT") is not None
    assert source.get_tickers() == ["AAPL", "MSFT"]


async def test_start_twice_raises(source_and_cache):
    source, _ = source_and_cache
    await source.start(["AAPL"])
    with pytest.raises(RuntimeError):
        await source.start(["AAPL"])


async def test_add_ticker_prices_immediately_and_is_idempotent(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL"])
    await source.add_ticker("PYPL")
    assert cache.get("PYPL") is not None
    await source.add_ticker("PYPL")
    assert source.get_tickers().count("PYPL") == 1


async def test_add_before_start_is_queued(source_and_cache):
    source, cache = source_and_cache
    await source.add_ticker("PYPL")
    await source.start(["AAPL"])
    assert set(source.get_tickers()) == {"AAPL", "PYPL"}
    assert cache.get("PYPL") is not None


async def test_remove_evicts_and_bumps_version(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL", "MSFT"])
    await source.stop()  # freeze background writes
    v = cache.version
    await source.remove_ticker("MSFT")
    assert "MSFT" not in cache and "MSFT" not in source.get_tickers()
    assert cache.version == v + 1
    await source.remove_ticker("MSFT")  # no-op
    assert cache.version == v + 1


async def test_background_updates_then_stop_freezes(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL"])
    v0 = cache.version
    await asyncio.sleep(0.1)
    assert cache.version > v0
    await source.stop()
    await source.stop()  # idempotent
    v1 = cache.version
    await asyncio.sleep(0.05)
    assert cache.version == v1
```

### 12.3 `test_massive_modes.py`

```python
from datetime import date

import pytest
from massive.exceptions import BadResponse

from app.market import PriceCache, UnknownTickerError
from app.market.massive_client import (
    MAX_BACKOFF,
    MassiveDataSource,
    classify_error,
    recent_weekdays,
)

from .fakes import BAD_KEY, FORBIDDEN, NOT_FOUND, RATE_LIMITED, FakeMassiveClient, snapshot_json


def make(fake, **kw):
    cache = PriceCache()
    return MassiveDataSource("k", cache, client=fake, **kw), cache


def test_classify():
    assert classify_error(BadResponse(RATE_LIMITED)) == "rate_limited"
    assert classify_error(BadResponse(FORBIDDEN)) == "forbidden"
    assert classify_error(BadResponse(BAD_KEY)) == "unauthorized"
    assert (
        classify_error(BadResponse('{"status":"NOT_AUTHORIZED","message":"Unknown API Key"}'))
        == "unauthorized"
    )
    assert classify_error(BadResponse(NOT_FOUND)) == "not_found"


async def test_starter_snapshot_uses_minute_close():
    src, cache = make(FakeMassiveClient({"AAPL": snapshot_json("AAPL", minute=190.1234567)}))
    await src.start(["AAPL"])
    assert cache.get_price("AAPL") == 190.1235  # 4 dp
    await src.stop()


async def test_prev_day_fallback_before_open():
    src, cache = make(FakeMassiveClient({"AAPL": snapshot_json("AAPL", prev=188.0)}))
    await src.start(["AAPL"])
    assert cache.get_price("AAPL") == 188.0
    await src.stop()


async def test_free_plan_switches_to_eod_and_throttles(monkeypatch):
    today = date.today().isoformat()
    fake = FakeMassiveClient(
        forbidden=True, grouped={today: [{"T": "AAPL", "c": 191.5}, {"T": "ZZZ", "c": 1}]}
    )
    monkeypatch.setattr(
        "app.market.massive_client.recent_weekdays",
        lambda start, stop_after, limit=4: [date.today()],
    )
    src, cache = make(fake, eod_refresh=900)
    await src.start(["AAPL"])
    assert src.mode == "eod" and cache.get_price("AAPL") == 191.5
    n, v = len(fake.calls), cache.version
    await src._poll_once()  # within eod_refresh
    assert len(fake.calls) == n and cache.version == v  # no call, no cache write
    await src.stop()


def test_recent_weekdays_skips_weekend():
    sunday = date(2026, 11, 29)
    assert recent_weekdays(sunday, None, limit=2) == [date(2026, 11, 27), date(2026, 11, 26)]
    assert recent_weekdays(date(2026, 12, 1), stop_after=date(2026, 11, 30)) == [
        date(2026, 12, 1),
        date(2026, 11, 30),
    ]


async def test_rate_limit_backoff_doubles_caps_and_resets():
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)})
    src, _ = make(fake, poll_interval=15)
    await src.start(["AAPL"])
    for expected in (30, 60, 120, 120):
        fake.raise_next = RATE_LIMITED
        await src._poll_once()
        assert src._delay == expected
    assert MAX_BACKOFF == 120
    await src._poll_once()
    assert src._delay == 15
    await src.stop()


async def test_bad_key_logged_once(caplog):
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)})
    src, _ = make(fake)
    await src.start(["AAPL"])
    for _ in range(3):
        fake.raise_next = BAD_KEY
        await src._poll_once()
    assert sum("rejected the API key" in r.message for r in caplog.records) == 1
    assert src._delay == 15
    await src.stop()


async def test_unknown_ticker_on_add():
    src, cache = make(FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)}))
    await src.start(["AAPL"])
    with pytest.raises(UnknownTickerError):
        await src.add_ticker("NOPE")
    assert "NOPE" not in src.get_tickers() and "NOPE" not in cache
    await src.stop()


async def test_unknown_ticker_on_add_eod_mode():
    src, _ = make(FakeMassiveClient(forbidden=True, prev={"AAPL": 190.0}))
    await src.start(["AAPL"])
    with pytest.raises(UnknownTickerError):
        await src.add_ticker("NOPE")
    await src.add_ticker("AAPL")
    await src.stop()


async def test_transient_error_on_add_tracks_without_price():
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "PYPL": snapshot_json("PYPL", last=70.0)}
    )
    src, cache = make(fake)
    await src.start(["AAPL"])
    fake.raise_next = RATE_LIMITED
    await src.add_ticker("PYPL")
    assert "PYPL" in src.get_tickers() and cache.get("PYPL") is None
    await src._poll_once()
    assert cache.get_price("PYPL") == 70.0
    await src.stop()


async def test_missing_ticker_keeps_last_price():
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "MSFT": snapshot_json("MSFT", last=2.0)}
    )
    src, cache = make(fake)
    await src.start(["AAPL", "MSFT"])
    del fake.snapshots["MSFT"]
    await src._poll_once()
    assert cache.get_price("MSFT") == 2.0
    await src.stop()
```

### 12.4 `test_cache_sim_stream.py`: cache, GBM maths, SSE generator

```python
import json

import numpy as np
import pytest

from app.market import PriceCache, create_stream_router
from app.market.simulator import GBMSimulator
from app.market.stream import _generate_events


def test_cache_4dp_and_timestamp_zero():
    c = PriceCache()
    assert c.update("X", 0.00456).price == 0.0046
    assert c.update("X", 1.0, timestamp=0.0).timestamp == 0.0
    assert c.last_updated is not None


def test_cache_first_update_flat_then_direction():
    c = PriceCache()
    assert c.update("A", 10).direction == "flat"
    u = c.update("A", 11)
    assert (u.previous_price, u.direction, u.change, u.change_percent) == (10, "up", 1.0, 10.0)


def test_gbm_reproducible_and_unrounded():
    a = GBMSimulator(["AAPL", "MSFT"], event_probability=0, rng=np.random.default_rng(1))
    b = GBMSimulator(["AAPL", "MSFT"], event_probability=0, rng=np.random.default_rng(1))
    pa = [a.step() for _ in range(50)]
    assert pa == [b.step() for _ in range(50)]
    assert any(round(p, 2) != p for p in pa[-1].values())


def test_cholesky_70_tickers_and_correlation():
    defaults = ["AAPL", "GOOGL", "MSFT", "AMZN", "TSLA", "NVDA", "META", "JPM", "V", "NFLX"]
    sim = GBMSimulator(defaults + [f"X{i}" for i in range(60)], rng=np.random.default_rng(0))
    assert sim._cholesky.shape == (70, 70)
    s = GBMSimulator(
        ["AAPL", "MSFT", "JPM", "V", "TSLA"],
        dt=1 / 252,
        event_probability=0,
        rng=np.random.default_rng(7),
    )
    rows = []
    prev = {t: s.get_price(t) for t in s.get_tickers()}
    for _ in range(20000):
        p = s.step()
        rows.append([np.log(p[t] / prev[t]) for t in s.get_tickers()])
        prev = p
    r = np.corrcoef(np.array(rows).T)
    assert abs(r[0, 1] - 0.6) < 0.03 and abs(r[2, 3] - 0.5) < 0.03 and abs(r[0, 4] - 0.3) < 0.03


def test_router_factory_has_no_shared_state():
    c = PriceCache()
    r1, r2 = create_stream_router(c), create_stream_router(c)
    assert r1 is not r2 and len(r1.routes) == 1 and len(r2.routes) == 1


class FakeRequest:
    client = None

    def __init__(self):
        self.disconnected = False

    async def is_disconnected(self):
        return self.disconnected


async def test_sse_generator_sends_retry_state_and_empty_map():
    c = PriceCache()
    c.update("AAPL", 190.0)
    req = FakeRequest()
    gen = _generate_events(c, req, interval=0.01)
    assert await gen.__anext__() == "retry: 1000\n\n"
    first = await gen.__anext__()
    assert first.startswith("data: ") and json.loads(first[6:])["AAPL"]["price"] == 190.0
    c.remove("AAPL")
    assert json.loads((await gen.__anext__())[6:]) == {}
    req.disconnected = True
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()


async def test_sse_heartbeat_when_idle():
    c = PriceCache()
    c.update("AAPL", 1.0)
    gen = _generate_events(c, FakeRequest(), interval=0.01, heartbeat=0.03)
    await gen.__anext__()  # retry
    await gen.__anext__()  # state
    assert await gen.__anext__() == ": ping\n\n"
    await gen.aclose()
```

The SSE generator is tested directly with a fake `Request`, so no `httpx` dependency is needed. An end-to-end SSE test belongs in the Playwright suite (`test/`).

Keep the existing GBM tests in `test_simulator.py` that do not depend on rounding or on the global RNG: positivity, add/remove, the event probability, and the default and unknown-ticker parameters.

---

## 13. Integration with the rest of the backend

These pieces live outside `app/market/`. They are given here because the market layer's guarantees depend on them being called correctly.

### 13.1 App lifecycle (`app/main.py`)

```python
import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))  # repo-root .env for local runs; a no-op in Docker (--env-file)

from fastapi import FastAPI, Request  # noqa: E402  (imports after load_dotenv on purpose)
from fastapi.staticfiles import StaticFiles  # noqa: E402

from app import db, portfolio  # noqa: E402
from app.market import PriceCache, create_market_data_source, create_stream_router  # noqa: E402
from app.tickers import tracked_tickers  # noqa: E402

price_cache = PriceCache()


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.init()                                    # schema + seed if needed (PLAN.md §7)
    source = create_market_data_source(price_cache)
    await source.start(tracked_tickers(conn))           # watchlist ∪ positions; cache primed
    app.state.market = source
    app.state.prices = price_cache
    app.state.trade_lock = asyncio.Lock()               # PLAN.md §8: serialises all trades
    portfolio.record_snapshot(conn, price_cache)        # first P&L point
    snapshots = asyncio.create_task(portfolio.snapshot_loop(conn, price_cache, every=30))
    try:
        yield
    finally:
        snapshots.cancel()
        await source.stop()


app = FastAPI(lifespan=lifespan)
app.include_router(create_stream_router(price_cache))
# app.include_router(portfolio_router); app.include_router(watchlist_router); ...


@app.get("/api/health")
async def health(request: Request) -> dict:
    return {
        "status": "ok",
        "market_source": request.app.state.market.name,
        "last_price_update": request.app.state.prices.last_updated,
    }


static_dir = Path(os.environ.get("FINALLY_STATIC_DIR", "static"))
if static_dir.is_dir():                                 # mounted last: /api/* wins
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
```

Route handlers reach the market layer through `request.app.state.market` and `request.app.state.prices`, or through small `Depends` helpers that return them.

### 13.2 Ticker validation (`app/tickers.py`)

```python
"""Ticker validation and tracked-set ownership (API layer, outside app/market)."""

from __future__ import annotations

import re
import sqlite3

from app.market import MarketDataSource, UnknownTickerError

TICKER_RE = re.compile(r"^[A-Z.]{1,10}$")  # BRK.B is Massive's class-share form


class TickerError(ValueError):
    """str(err) is the exact `detail` text (PLAN.md §8)."""


def normalize_ticker(raw: str) -> str:
    t = raw.strip().upper()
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
```

How each caller handles a `TickerError`:

```python
# routes: 400 with the exact detail text
try:
    ticker = normalize_ticker(body.ticker)
    await ensure_tracked(request.app.state.market, ticker)
except TickerError as e:
    raise HTTPException(status_code=400, detail=str(e))

# chat: a failed action, never an HTTP error
except TickerError as e:
    outcomes.append({"ticker": raw, "action": "add", "status": "failed", "error": str(e)})
```

| Input | Simulator | Massive |
|---|---|---|
| `" pypl "` | `PYPL`, priced at once (random seed) | `PYPL`, priced at once (1 call) |
| `"brk.b"` | `BRK.B` | `BRK.B` (Massive's class-share form) |
| `"BRK-B"`, `"AAPL1"`, `""`, 11+ letters | 400 `Invalid ticker` | 400 `Invalid ticker` (no API call) |
| `"ZZZZQ"` | accepted | 400 `Unknown ticker` |

### 13.3 Smoke test results (prototype under uvicorn, simulator mode)

```
GET  /api/health                     {"status":"ok","market_source":"simulator","last_price_update":1795925515.919}
POST /api/watchlist {"ticker":" pypl "}  {"ticker":"PYPL","price":90.8095}       ← priced immediately
POST /api/watchlist {"ticker":"bad1"}    {"detail":"Invalid ticker"}             ← 400
GET  /api/stream/prices              retry: 1000 / data: {"AAPL":{...},"MSFT":{...},"PYPL":{...}} every 0.5 s
```

### 13.4 Who owns the tracked set

The tracked set is **watchlist ∪ positions**. The market source does no reference counting.

| Event | Calls, in order |
|---|---|
| Startup | `source.start(tracked_tickers(conn))` |
| Watchlist add (manual or chat) | `normalize_ticker` → `ensure_tracked` → insert the row (idempotent: 200 if it already exists) |
| Buy of a ticker not on the watchlist | as for watchlist add (the ticker **stays** on the watchlist even if the trade then fails), then the trade |
| Watchlist remove | delete the row → `release_if_unused` (a held ticker stays priced) |
| Sell down to zero | delete the position row in the trade transaction, commit → `release_if_unused`, **while still holding the trade lock** |

Every buy of an untracked ticker adds it to the watchlist first. A sell to zero can therefore only release a ticker the user already removed from the watchlist while holding it. Releasing it while the trade lock is held means a concurrent buy cannot find the ticker gone from the cache.

### 13.5 Reading prices in the trade path

```python
async def execute_trade(app, conn, ticker: str, side: str, quantity: float) -> dict:
    async with app.state.trade_lock:
        update = app.state.prices.get(ticker)
        if update is None:
            raise TradeError("No price yet, retry")      # e.g. Massive add that hit a transient error
        fill = update.price                             # 4 dp
        amount = round(quantity * fill, 2)              # PLAN.md §8 cash rule
        ...                                              # one SQLite transaction, then a snapshot
```

Valuation code (portfolio, snapshots, chat context) uses `cache.get_price(t)`. When it returns `None`, it uses `avg_cost` (PLAN.md §7).

---

## 14. Changes against the current code

### 14.1 Source changes

| # | File | Change |
|---|---|---|
| M1, M2, M3 | `massive_client.py` | Rewritten (§9). Uses `pick_price` with its fallback chain, the poll timestamp, and EOD mode on 403. The current code produces **no prices** on any plan |
| M5 | `massive_client.py` | `RESTClient(..., retries=0)`, built in `__init__` (a fake can be injected through `client=`) |
| C3 | `massive_client.py` | 429 backoff (×2, cap 120 s, reset on success). 401 logged once. Missing tickers logged at DEBUG |
| C4 | `massive_client.py` | `add_ticker` validates and prices with one call, and raises `UnknownTickerError` |
| — | `massive_client.py` | `add_ticker` and `remove_ticker` no longer uppercase or strip. The API layer does this (rule 2) |
| C1, C5 | `stream.py` | Router created inside the factory. `CancelledError` re-raised. `{}` sent when empty. `: ping` heartbeat |
| C2, C6 | `cache.py` | 4 dp. `is not None` timestamp check. `remove` bumps the version. `last_updated` added. `version` read under the lock |
| C7, C8, C10 | `simulator.py` | Add before start is queued with a warning. Start twice raises. `step()` is unrounded |
| — | `simulator.py` | Injected RNG. One timestamp per tick. `dt` follows the interval. Early return on a duplicate add. Per-ticker parameter copies. `name` |
| — | `interface.py` | `name` ClassVar. Documents `RuntimeError`, `UnknownTickerError` and queuing |
| — | `errors.py`, `__init__.py` | New `UnknownTickerError`, exported |
| — | `app/tickers.py` | New (§13.2) |
| — | `backend/CLAUDE.md`, `MARKET_DATA_SUMMARY.md` | Update once the changes land (they describe the 2 dp cache and the old Massive behaviour) |

### 14.2 Deviations from `MARKET_INTERFACE.md` / `MARKET_SIMULATOR.md`

Found while running the prototype:
1. `classify_error` checks for "api key" before "not authorized" (§9.3). In the earlier order, a bad key could switch the source to EOD mode.
2. `_fetch_one` handles `get_snapshot_ticker` returning `[]`.
3. `MassiveDataSource` queues `add_ticker` calls made before `start()`, like the simulator, so the contract is the same for both sources.
4. The SSE generator sends `{}` and heartbeats, and `dt` is derived from `update_interval`.

### 14.3 Existing tests that will fail and need rewriting

Running the current 73 tests against the target code gives 10 failures, all expected:

| Test | Why | Action |
|---|---|---|
| `test_cache.py::test_price_rounding` | asserts 2 dp | assert 4 dp |
| `test_simulator.py::test_prices_rounded_to_two_decimals` | asserts 2 dp from `step()` | assert the values are unrounded |
| `test_factory.py::test_massive_receives_api_key` | reads `source._api_key` | assert `isinstance(..., MassiveDataSource)` only |
| `test_massive.py` (7 tests) | `MagicMock` snapshots, `_fetch_snapshots` returning a list, case normalisation in `add_ticker` | delete; replaced by §12.2 and §12.3 |

---

## 15. Edge cases and failure behaviour

| Situation | Behaviour |
|---|---|
| Empty tracked set at startup | `start([])` succeeds. The SSE stream sends `retry` and then only heartbeats. The first add starts the prices |
| Trade on a ticker with no cached price | 400 `No price yet, retry` (only possible in Massive mode, after a transient error during add) |
| Massive network down at startup | App starts. `last_price_update: null`. Polls keep retrying |
| Massive bad key | One ERROR log. Polls continue at 15 s. `last_price_update` stays `null`, or stops moving |
| Massive rate limited | Polls back off to 30, 60, 120, 120 s… then return to 15 s after a success. The dot goes yellow after 60 s without a message |
| Free plan | EOD closes. A message at start, then one per 15 min refresh. Yellow dot between messages (stale by design). Header values are still correct |
| Ticker delisted mid-session (Massive) | Missing from poll responses: DEBUG log, and the last price is kept |
| Ticker removed while a Massive poll is in flight | Its result is dropped (`current` check). The cache stays clean |
| Client disconnects from SSE | `is_disconnected()` ends the generator within 0.5 s. On server shutdown, cancellation propagates |
| Restart | The simulator restarts from the seeds (no price persistence), so P&L jumps. This is acceptable for a demo |
| Simulator step raises | Stack trace logged. The next tick carries on |

---

## 16. Configuration

| Setting | Where | Default |
|---|---|---|
| `MASSIVE_API_KEY` | env | empty → simulator |
| Simulator `update_interval`, `event_probability`, `dt`, `rng` | `SimulatorDataSource(...)` | 0.5 s, 0.001, `interval / 5,896,800`, fresh generator |
| Massive `poll_interval`, `eod_refresh`, `client` | `MassiveDataSource(...)` | 15 s, 900 s, real `RESTClient(retries=0)` |
| SSE `interval`, `heartbeat` | `create_stream_router(...)` | 0.5 s, 15 s |
| Seed prices, volatilities, correlation groups | `seed_prices.py` | §7 |

No new environment variables. To poll faster on a paid plan, pass `poll_interval` in `factory.py`. 2–5 s suits plans with unlimited calls.
