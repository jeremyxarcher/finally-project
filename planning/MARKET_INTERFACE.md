# Market Data Interface: Unified Python API

How FinAlly gets stock prices. One interface with two implementations: the **Massive** REST poller when `MASSIVE_API_KEY` is set, and the **GBM simulator** otherwise. Everything downstream (SSE, portfolio valuation, trade execution, LLM context, `/api/health`) reads one shared `PriceCache` and never knows which source is running.

Related docs:
- `MASSIVE_API.md`: endpoints, plan tiers, SDK field names (the facts this design depends on)
- `MARKET_SIMULATOR.md`: the simulator's model and code structure
- `PLAN.md` §6: the product contract this design implements

The package already exists in `backend/app/market/`, with 73 passing tests. This document is the **target design**: what to keep, what to change, and why. §8 lists every change against the current code.

---

## 1. Shape of the system

```
                    create_market_data_source(cache)        reads MASSIVE_API_KEY
                                  │
               ┌──────────────────┴──────────────────┐
               ▼                                     ▼
     SimulatorDataSource                     MassiveDataSource
     (GBM, every 0.5 s)                      (REST poll, every 15 s;
                                              snapshot mode or EOD mode)
               │  cache.update(ticker, price, ts)    │
               └──────────────────┬──────────────────┘
                                  ▼
                             PriceCache  ── version counter, latest/previous price per ticker
                                  │
     ┌───────────────┬────────────┼──────────────┬──────────────────┐
     ▼               ▼            ▼              ▼                  ▼
 SSE stream     GET /api/     trade engine   chat context     GET /api/health
 /api/stream/   watchlist,    (fill price)   (live prices)    (source name,
 prices         /portfolio                                     last update)
```

Rules:
1. **Producers write, consumers read.** Only the active data source writes to the cache. Consumers never call the data source to get a price.
2. **The market layer does not validate tickers.** The API layer normalises and validates first (§6). The market layer receives clean uppercase symbols.
3. **The market layer does not decide what is tracked.** The watchlist/portfolio layer owns the tracked set (watchlist ∪ positions) and calls `add_ticker` / `remove_ticker` (§7).
4. **After `add_ticker` returns, the ticker has a cached price** (simulator: always; Massive: whenever the provider returned one). A new ticker can be traded straight away.

---

## 2. Public API (`app.market`)

```python
from app.market import (
    PriceUpdate,                # frozen dataclass, one ticker's latest price
    PriceCache,                 # thread-safe store, shared by all readers
    MarketDataSource,           # ABC implemented by both sources
    UnknownTickerError,         # raised by add_ticker when the provider has no such symbol
    create_market_data_source,  # factory: Massive if MASSIVE_API_KEY else simulator
    create_stream_router,       # FastAPI router for GET /api/stream/prices
)
```

### 2.1 `PriceUpdate` (`models.py`, unchanged)

```python
@dataclass(frozen=True, slots=True)
class PriceUpdate:
    ticker: str
    price: float             # rounded to 4 dp by the cache
    previous_price: float    # price before this update (== price on the first update)
    timestamp: float         # Unix seconds: when FinAlly received this price

    change: float            # property: price - previous_price, 4 dp
    change_percent: float    # property: % vs previous_price, 4 dp
    direction: str           # property: "up" | "down" | "flat"
    def to_dict(self) -> dict: ...   # the per-ticker object in the SSE payload
```

`change` and `change_percent` are relative to the **previous tick**, not the previous close (PLAN.md §6).

**Timestamp meaning.** `timestamp` is the time FinAlly *received* the price (the simulator tick time or the Massive poll time). It is **not** the exchange trade time. This keeps timestamps increasing for each ticker, which Lightweight Charts requires, and gives the simulator and Massive the same meaning. `/api/health` reports it directly. The provider's own data time (for example a 15-minute-delayed trade) is only logged at debug level.

### 2.2 `PriceCache` (`cache.py`)

```python
class PriceCache:
    def update(self, ticker: str, price: float, timestamp: float | None = None) -> PriceUpdate
    def get(self, ticker: str) -> PriceUpdate | None
    def get_price(self, ticker: str) -> float | None
    def get_all(self) -> dict[str, PriceUpdate]       # shallow copy
    def remove(self, ticker: str) -> None
    @property
    def version(self) -> int                          # +1 on every update and remove
    @property
    def last_updated(self) -> float | None            # newest timestamp in the cache, or None
```

Target `update`:

```python
def update(self, ticker: str, price: float, timestamp: float | None = None) -> PriceUpdate:
    with self._lock:
        ts = timestamp if timestamp is not None else time.time()   # 0.0 is a valid value
        prev = self._prices.get(ticker)
        price = round(price, 4)                                    # 4 dp keeps sub-dollar tickers
        previous_price = prev.price if prev else price
        update = PriceUpdate(ticker=ticker, price=price, previous_price=previous_price, timestamp=ts)
        self._prices[ticker] = update
        self._version += 1
        if self._last_updated is None or ts > self._last_updated:
            self._last_updated = ts
        return update

def remove(self, ticker: str) -> None:
    with self._lock:
        if self._prices.pop(ticker, None) is not None:
            self._version += 1          # SSE sends a payload without the removed ticker
```

Why `remove` bumps the version: without it, a removed ticker stays in the clients' last SSE payload until the next price tick. On Massive that can be up to 15 s.

### 2.3 `MarketDataSource` (`interface.py`)

```python
class MarketDataSource(ABC):
    name: ClassVar[str]          # "simulator" | "massive", reported by /api/health

    @abstractmethod
    async def start(self, tickers: list[str]) -> None:
        """Start producing prices for `tickers` (already validated, uppercase).

        Puts an initial price in the cache for every ticker it can price before returning,
        then starts the background task. Raises RuntimeError if called twice.
        """

    @abstractmethod
    async def stop(self) -> None:
        """Cancel the background task. Idempotent. No cache writes after it returns."""

    @abstractmethod
    async def add_ticker(self, ticker: str) -> None:
        """Begin tracking `ticker`. No-op if already tracked.

        On return the ticker has a cached price (if the provider has one).
        Raises UnknownTickerError if the provider says the symbol does not exist (Massive only).
        """

    @abstractmethod
    async def remove_ticker(self, ticker: str) -> None:
        """Stop tracking `ticker` and remove it from the cache. No-op if not tracked."""

    @abstractmethod
    def get_tickers(self) -> list[str]:
        """Currently tracked tickers, in insertion order."""
```

`UnknownTickerError` lives in `app/market/errors.py`:

```python
class UnknownTickerError(ValueError):
    """The market data provider has no data for this symbol."""
    def __init__(self, ticker: str) -> None:
        super().__init__(f"Unknown ticker: {ticker}")
        self.ticker = ticker
```

### 2.4 Factory (`factory.py`)

```python
def create_market_data_source(price_cache: PriceCache) -> MarketDataSource:
    """MASSIVE_API_KEY set and non-empty -> MassiveDataSource, else SimulatorDataSource.

    Returns an unstarted source. The caller must `await source.start(tickers)`.
    """
    api_key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if api_key:
        logger.info("Market data source: Massive API")
        return MassiveDataSource(api_key=api_key, price_cache=price_cache)
    logger.info("Market data source: GBM simulator")
    return SimulatorDataSource(price_cache=price_cache)
```

`.env` must be loaded (with `python-dotenv`, PLAN.md §5) **before** the factory runs. Do this at the top of the lifespan hook, or at import time in `app/main.py`.

### 2.5 SSE router (`stream.py`)

```python
def create_stream_router(price_cache: PriceCache) -> APIRouter:
    router = APIRouter(prefix="/api/stream", tags=["streaming"])   # created inside the factory

    @router.get("/prices")
    async def stream_prices(request: Request) -> StreamingResponse:
        return StreamingResponse(
            _generate_events(price_cache, request),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    return router
```

`_generate_events` sends `retry: 1000` first. Then, every 0.5 s, if `price_cache.version` has changed, it sends one `data:` line: a JSON map of **every** cached ticker to `PriceUpdate.to_dict()`. The cache holds exactly the tracked set (watchlist ∪ positions). On `asyncio.CancelledError` it logs and **re-raises**.

---

## 3. Lifecycle in the FastAPI app

```python
# app/main.py (sketch)
from contextlib import asynccontextmanager
from dotenv import find_dotenv, load_dotenv
from fastapi import FastAPI

from app.market import PriceCache, create_market_data_source, create_stream_router

load_dotenv(find_dotenv(usecwd=True))          # repo-root .env for local runs; no-op in Docker

price_cache = PriceCache()

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()                                  # schema + seed if needed (PLAN.md §7)
    source = create_market_data_source(price_cache)
    tracked = db.watchlist_tickers() | db.position_tickers()
    await source.start(sorted(tracked))        # cache is primed before the first request
    app.state.market = source
    app.state.prices = price_cache
    await portfolio.record_snapshot()          # first P&L point (held tickers with no price use avg_cost)
    snapshot_task = asyncio.create_task(portfolio.snapshot_loop(every=30))
    try:
        yield
    finally:
        snapshot_task.cancel()
        await source.stop()

app = FastAPI(lifespan=lifespan)
app.include_router(create_stream_router(price_cache))
# ... /api routers, then StaticFiles(html=True) mounted at "/" last
```

Health endpoint:

```python
@router.get("/api/health")
async def health(request: Request) -> dict:
    return {
        "status": "ok",
        "market_source": request.app.state.market.name,
        "last_price_update": request.app.state.prices.last_updated,
    }
```

In Massive mode, `last_updated` is the time of the last successful poll, because the poller stamps every price with its poll time. It stops moving when polls fail, so a stale feed shows up in `/api/health`.

---

## 4. Simulator implementation (summary)

Details are in `MARKET_SIMULATOR.md`. The contract it meets:

| Method | Behaviour |
|---|---|
| `start(tickers)` | Builds a `GBMSimulator`, writes the seed price of every ticker to the cache, starts a 0.5 s loop. Raises `RuntimeError` on a second call |
| `add_ticker(t)` | Adds `t` to the GBM (seed price from `SEED_PRICES`, else random $50–$300) and writes its price to the cache immediately. Never raises `UnknownTickerError`. Before `start()`: logs a warning and queues `t` for `start()` |
| `remove_ticker(t)` | Removes it from the GBM and the cache |
| `name` | `"simulator"` |

---

## 5. Massive implementation (`massive_client.py`)

### 5.1 Behaviour

- **Two modes, chosen at runtime.** The plan a key holds cannot be queried (see `MASSIVE_API.md` §2), so the source tries a snapshot first:
  - **snapshot mode** (Starter and above): every poll makes one `get_snapshot_all(tickers=...)` call. The price is taken from `fmv` → `last_trade` → `min.close` → `day.close` → `prev_day.close`.
  - **EOD mode** (free Basic plan, where snapshots return 403): `get_grouped_daily_aggs(date)` gives the most recent trading day's closes. Those prices only change once a day, so EOD mode makes this call at most once every `eod_refresh` seconds (15 min), not every poll.
- **Rate limiting:** on 429 the poll delay doubles each time, capped at 120 s, and resets to `poll_interval` after the next successful poll. The SDK's own retries are turned off (`retries=0`) so that it does not use up the budget.
- **401:** logged once at ERROR, then polling continues at the normal interval.
- **Missing tickers** in a poll response are logged at DEBUG level and keep their last cached price.
- **`add_ticker`** makes one single-ticker call (`get_snapshot_ticker`, or `get_previous_close_agg` in EOD mode) and writes the price to the cache immediately. No data → `UnknownTickerError`. A transient failure (network, 429) does not reject the ticker. The ticker is added without a price, and the next poll prices it. Until then, trades get "no price yet, retry" (PLAN.md §8).

### 5.2 Code

```python
"""Massive REST API data source (snapshot polling, or end-of-day on the free plan)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import ClassVar, Literal

from massive import RESTClient
from massive.exceptions import BadResponse
from massive.rest.models import SnapshotMarketType, TickerSnapshot

from .cache import PriceCache
from .errors import UnknownTickerError
from .interface import MarketDataSource

logger = logging.getLogger(__name__)

Mode = Literal["snapshot", "eod"]
MAX_BACKOFF = 120.0


def classify_error(err: BadResponse) -> str:
    """The SDK drops the HTTP status, so classify by body text (MASSIVE_API.md §6)."""
    text = str(err).lower()
    if any(s in text for s in ("maximum requests", "exceeded", "rate limit", "too many requests")):
        return "rate_limited"
    if "not_authorized" in text or "not entitled" in text or "not authorized" in text:
        return "forbidden"
    if "api key" in text:
        return "unauthorized"
    if "not_found" in text or "not found" in text:
        return "not_found"
    return "other"


def pick_price(snap: TickerSnapshot) -> float | None:
    """Best available price across plan tiers (MASSIVE_API.md §3.2)."""
    if snap.fair_market_value:
        return snap.fair_market_value
    if snap.last_trade and snap.last_trade.price:
        return snap.last_trade.price
    if snap.min and snap.min.close:
        return snap.min.close
    if snap.day and snap.day.close:
        return snap.day.close
    if snap.prev_day and snap.prev_day.close:
        return snap.prev_day.close
    return None


def _recent_weekdays(start: date, stop_after: date | None, limit: int = 4) -> list[date]:
    """start, start-1, ... skipping Sat/Sun, newest first, stopping at stop_after (inclusive)."""
    out, d = [], start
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
        client: RESTClient | None = None,          # injectable for tests
    ) -> None:
        self._cache = price_cache
        self._interval = poll_interval
        self._eod_refresh = eod_refresh
        self._client = client or RESTClient(api_key=api_key, retries=0)
        self._tickers: list[str] = []
        self._task: asyncio.Task | None = None
        self._started = False
        self._mode: Mode = "snapshot"
        self._delay = poll_interval
        self._auth_logged = False
        self._eod_date: date | None = None
        self._eod_closes: dict[str, float] = {}
        self._eod_fetched_at = 0.0

    # ---- lifecycle -------------------------------------------------------

    async def start(self, tickers: list[str]) -> None:
        if self._started:
            raise RuntimeError("MassiveDataSource.start() called twice")
        self._started = True
        self._tickers = list(dict.fromkeys(tickers))
        await self._poll_once()                      # also detects snapshot vs EOD mode
        self._task = asyncio.create_task(self._poll_loop(), name="massive-poller")
        logger.info("Massive poller started: %d tickers, mode=%s, %.0fs interval",
                    len(self._tickers), self._mode, self._interval)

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
        try:
            price = await self._fetch_one(ticker)    # raises UnknownTickerError
        except UnknownTickerError:
            raise
        except Exception as e:                       # transient: track it, the next poll prices it
            logger.warning("Massive: could not price %s on add (%s); next poll will", ticker, e)
            price = None
        self._tickers.append(ticker)
        if price is not None:
            self._cache.update(ticker, price)

    async def remove_ticker(self, ticker: str) -> None:
        self._tickers = [t for t in self._tickers if t != ticker]
        self._eod_closes.pop(ticker, None)
        self._cache.remove(ticker)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)

    # ---- polling ---------------------------------------------------------

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._delay)
            await self._poll_once()

    async def _poll_once(self) -> None:
        tickers = list(self._tickers)                # copy: add/remove may run while we're in a thread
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
                logger.warning("Massive key has no snapshot access (free plan?). "
                               "Switching to end-of-day prices.")
                self._mode = "eod"
                await self._poll_once()
                return
            if kind == "rate_limited":
                self._delay = min(self._delay * 2, MAX_BACKOFF)
                logger.warning("Massive rate limited; next poll in %.0fs", self._delay)
                return
            if kind == "unauthorized":
                if not self._auth_logged:
                    logger.error("Massive rejected the API key (401). Check MASSIVE_API_KEY.")
                    self._auth_logged = True
                return
            logger.error("Massive poll failed: %s", e)
            return
        except Exception:
            logger.exception("Massive poll failed")
            return

        self._delay = self._interval                 # success: reset backoff
        now = time.time()
        current = set(self._tickers)                 # skip tickers removed during the fetch
        for ticker, price in prices.items():
            if ticker in current:
                self._cache.update(ticker, price, now)
        missing = set(tickers) - prices.keys()
        if missing:
            logger.debug("Massive poll: no data for %s", sorted(missing))

    def _fetch_snapshots(self, tickers: list[str]) -> dict[str, float]:
        snaps = self._client.get_snapshot_all(market_type=SnapshotMarketType.STOCKS, tickers=tickers)
        out: dict[str, float] = {}
        for snap in snaps:
            price = pick_price(snap)
            if snap.ticker and price is not None:
                out[snap.ticker] = price
        return out

    async def _eod_prices(self, tickers: list[str]) -> dict[str, float]:
        """Refresh the grouped daily bar at most every eod_refresh seconds; else reuse it."""
        # Only time drives refreshes. (A "ticker missing" trigger would refetch every poll
        # for a symbol the grouped bar never contains.) add_ticker stores its own close.
        if time.monotonic() - self._eod_fetched_at >= self._eod_refresh:
            today = datetime.now(timezone.utc).date()
            for d in _recent_weekdays(today, stop_after=self._eod_date):
                bars = await asyncio.to_thread(self._client.get_grouped_daily_aggs, d.isoformat())
                if bars:
                    self._eod_date = d
                    self._eod_closes = {b.ticker: b.close for b in bars if b.ticker and b.close}
                    break
            self._eod_fetched_at = time.monotonic()
            return {t: self._eod_closes[t] for t in tickers if t in self._eod_closes}
        return {}                                    # nothing new: do not touch the cache

    async def _fetch_one(self, ticker: str) -> float:
        if self._mode == "snapshot":
            try:
                snap = await asyncio.to_thread(
                    self._client.get_snapshot_ticker, SnapshotMarketType.STOCKS, ticker)
            except BadResponse as e:
                kind = classify_error(e)
                if kind == "not_found":
                    raise UnknownTickerError(ticker) from e
                if kind != "forbidden":
                    raise
                self._mode = "eod"                   # fall through to the EOD lookup
            else:
                price = pick_price(snap) if snap else None
                if price is None:
                    raise UnknownTickerError(ticker)
                return price
        bars = await asyncio.to_thread(self._client.get_previous_close_agg, ticker)
        if not bars or not bars[0].close:
            raise UnknownTickerError(ticker)
        self._eod_closes[ticker] = bars[0].close
        return bars[0].close
```

Notes on this code:
- In EOD mode, polls that are not due for a refresh return `{}`. The cache is not touched, so the SSE version does not change and the frontend's connection dot turns **yellow** after 60 s. This is deliberate. PLAN.md §2 defines yellow as "stream open but no message for 60s (stale prices)", which is true of end-of-day data. The header still shows correct closing prices.
- The cost on the free tier: snapshot detection costs 1 call at start. The first EOD lookup costs 1–4 calls: weekends are skipped without a call, and each holiday or not-yet-published day costs one. Later EOD refreshes cost 1–2 calls every 15 min. Each ticker add costs 1 call. That fits easily in 5/min.
- Date handling uses the UTC date and walks back over weekdays, so `tzdata` is not needed in the slim image. Querying "tomorrow" in UTC during the US evening returns nothing and simply falls back one day.
- `start()` failing to price anything (network down, bad key) does not raise. The app starts, `/api/health` shows `last_price_update: null`, and trades return "no price yet, retry".

---

## 6. Ticker validation (API layer, not market layer)

One helper, used by the watchlist endpoints, the trade endpoint and chat actions. Put it in `app/tickers.py`, outside `app/market/`:

```python
import re

from app.market import MarketDataSource, UnknownTickerError

TICKER_RE = re.compile(r"^[A-Z.]{1,10}$")

class TickerError(ValueError):
    """Message is the exact `detail` string (PLAN.md §8)."""

def normalize_ticker(raw: str) -> str:
    t = raw.strip().upper()
    if not TICKER_RE.fullmatch(t):
        raise TickerError("Invalid ticker")
    return t

async def ensure_tracked(source: MarketDataSource, ticker: str) -> None:
    """Called on watchlist add and before a buy of an untracked ticker."""
    try:
        await source.add_ticker(ticker)              # idempotent; seeds the cache
    except UnknownTickerError:
        raise TickerError("Unknown ticker")
```

Routes turn `TickerError` into `HTTPException(400, detail=str(e))`. Chat turns it into `{"status": "failed", "error": str(e)}`.

---

## 7. Who owns the tracked set

The tracked set is **watchlist ∪ positions**. The portfolio/watchlist layer keeps the market source in sync with it. The market source does no reference counting.

| Event | Call |
|---|---|
| Startup | `source.start(sorted(watchlist ∪ positions))` |
| Watchlist add | `ensure_tracked(source, t)`, then insert the row |
| Buy of a ticker not on the watchlist | Add it to the watchlist (PLAN.md §8, so `ensure_tracked` runs), then trade |
| Watchlist remove | Delete the row, then `release_if_unused(t)` |
| Sell to zero | Delete the position row (commit), then `release_if_unused(t)` |

```python
async def release_if_unused(source: MarketDataSource, conn, ticker: str) -> None:
    """remove_ticker only when the ticker is in neither the watchlist nor positions."""
    on_watchlist = conn.execute(
        "SELECT 1 FROM watchlist WHERE user_id = 'default' AND ticker = ?", (ticker,)).fetchone()
    held = conn.execute(
        "SELECT 1 FROM positions WHERE user_id = 'default' AND ticker = ?", (ticker,)).fetchone()
    if not on_watchlist and not held:
        await source.remove_ticker(ticker)
```

Since every buy of an untracked ticker puts it on the watchlist first, a "sell to zero" can only release a ticker that the user had already removed from the watchlist while still holding it. Call `release_if_unused` after the trade transaction commits, while the trade lock is still held, so that a concurrent buy cannot be lost.

---

## 8. Changes against the current code

Items C1–C8 come from `planning/REVIEW.md`. M1–M5 are new findings from this research. M1 and M2 mean **Massive mode does not currently produce any prices**.

| # | File | Current | Target |
|---|---|---|---|
| **M1** | `massive_client.py` | Reads `snap.last_trade.timestamp`. The SDK's `LastTrade` has no such attribute (it is `sip_timestamp`). Verified: `hasattr(TickerSnapshot.from_dict({...}).last_trade, "timestamp") is False`. Every snapshot hits `AttributeError` and is skipped | Use `pick_price()`. Stamp with poll time (§2.1) |
| **M2** | `massive_client.py` | Divides `lastTrade.t` by 1000 as if it were milliseconds. It is nanoseconds | No longer needed (poll time). If a data timestamp is logged, divide ns by 1e9 |
| **M3** | `massive_client.py` | Only `last_trade.price`. Starter plans have no `lastTrade`, so Starter keys get no prices. The free plan gets 403 on every poll | `pick_price()` fallback chain, plus EOD mode on 403 |
| **M4** | `tests/market/test_massive.py` | `MagicMock` snapshots accept any attribute, so M1 went unnoticed | Build fixtures with `TickerSnapshot.from_dict(<docs sample JSON>)` and `GroupedDailyAgg.from_dict(...)`. Inject a fake client through the `client=` constructor argument |
| **M5** | `massive_client.py` | `RESTClient()` default `retries=3` retries 429 three times inside the SDK | `RESTClient(api_key=..., retries=0)`, with the backoff in our loop |
| C1 | `stream.py` | Module-level `router`; each factory call adds a duplicate route | Create `APIRouter` inside `create_stream_router` |
| C2 | `cache.py` | `round(price, 2)` | `round(price, 4)` |
| C3 | `massive_client.py` | No backoff; one ERROR log every 15 s | 429 backoff (×2, cap 120 s, reset on success). 401 logged once. Missing tickers logged at DEBUG |
| C4 | `massive_client.py` | `add_ticker` only appends to the list | One single-ticker call; price cached at once; `UnknownTickerError` |
| C5 | `stream.py` | `except CancelledError:` swallows it | Log, then `raise` |
| C6 | `cache.py` | `timestamp or time.time()` | `timestamp if timestamp is not None else time.time()` |
| C7 | `simulator.py` | `add_ticker` before `start()` is silently ignored | Warn and queue for `start()` |
| C8 | `simulator.py` | `start()` twice leaks a task | `RuntimeError` (both sources) |
| — | `interface.py` | No source name; docstring says start-twice is "undefined" | Add `name` ClassVar; document `RuntimeError` and `UnknownTickerError` |
| — | `cache.py` | No way to get the latest timestamp; `remove` does not bump `version` | Add `last_updated`; `remove` bumps `version` |
| — | `simulator.py` | `step()` rounds to 2 dp | Return unrounded floats; the cache rounds to 4 dp (see `MARKET_SIMULATOR.md`) |
| — | `__init__.py` | — | Export `UnknownTickerError` |
| — | `backend/CLAUDE.md`, `MARKET_DATA_SUMMARY.md` | Describe the 2 dp cache and the old Massive behaviour | Update after the changes land |

---

## 9. Testing the interface

Run the same contract tests against both implementations (parametrised fixture). For Massive, use a fake client:

```python
class FakeMassiveClient:
    def __init__(self, snapshots=None, forbidden=False, grouped=None, prev=None):
        self.snapshots, self.forbidden = snapshots or {}, forbidden
        self.grouped, self.prev = grouped or {}, prev or {}
        self.calls: list[str] = []

    def get_snapshot_all(self, market_type, tickers):
        self.calls.append("snapshot_all")
        if self.forbidden:
            raise BadResponse('{"status":"NOT_AUTHORIZED","message":"You are not entitled to this data."}')
        return [TickerSnapshot.from_dict(self.snapshots[t]) for t in tickers if t in self.snapshots]
    # get_snapshot_ticker, get_grouped_daily_aggs, get_previous_close_agg likewise
```

Contract tests (both sources):
- After `start(["AAPL", "MSFT"])` returns, both tickers have cached prices.
- `start()` twice → `RuntimeError`.
- After `add_ticker("PYPL")` returns, `cache.get("PYPL")` is set; adding it a second time is a no-op.
- `remove_ticker` evicts the ticker from the cache and bumps `version`.
- `stop()` is idempotent, and nothing is written to the cache after it.
- Prices are stored with 4 dp (`cache.update("X", 0.00456).price == 0.0046`).

Massive-only tests:
- Starter-style snapshot (no `lastTrade`): the price comes from `min.c`.
- Forbidden snapshot → EOD mode; grouped closes go to the cache; a second poll within `eod_refresh` makes no API call.
- Weekend date → walks back to Friday.
- Rate-limit body → delay doubles to 120 s at most, then resets after a success.
- Unknown ticker on add → `UnknownTickerError`, and the ticker is not tracked.
- Transient error on add → the ticker is tracked with no price.
