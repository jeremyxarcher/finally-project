# Market Data Backend — Summary

**Status:** Complete and tested. Implements `planning/MARKET_DATA_DESIGN.md` in full, including every market-data fix from `REVIEW.md` (C1–C10) and `MARKET_INTERFACE.md` §8 (M1–M5).

## What Was Built

The market data subsystem in `backend/app/market/`, plus the API-layer ticker helpers in `backend/app/tickers.py`.

### Architecture

```
MarketDataSource (ABC, name = "simulator" | "massive")
├── SimulatorDataSource  →  correlated GBM, tick every 0.5 s (default, no API key needed)
└── MassiveDataSource    →  Massive REST poller, every 15 s, snapshot mode (paid) or EOD mode (free)
        │  cache.update(ticker, price, ts)
        ▼
   PriceCache (thread-safe, 4 dp, version counter, last_updated)
        │
        ├──→ SSE stream endpoint (/api/stream/prices)
        ├──→ Watchlist / portfolio valuation, trade execution, chat context
        └──→ /api/health (market_source, last_price_update)
```

### Modules

| File | Purpose |
|------|---------|
| `models.py` | `PriceUpdate`: frozen dataclass; `change`, `change_percent` (vs previous tick), `direction`, `to_dict()` |
| `errors.py` | `UnknownTickerError` (raised by Massive `add_ticker` only) |
| `cache.py` | `PriceCache`: 4 dp rounding, `version` (bumped on update and effective remove), `last_updated` |
| `interface.py` | `MarketDataSource` ABC: `start / stop / add_ticker / remove_ticker / get_tickers`, `name` |
| `seed_prices.py` | Seed prices, per-ticker σ/μ, correlation groups |
| `simulator.py` | `GBMSimulator` (pure maths, one injected numpy RNG, unrounded) + `SimulatorDataSource` (async adapter) |
| `massive_client.py` | `MassiveDataSource`, `pick_price` fallback chain, `classify_error`, `recent_weekdays` |
| `factory.py` | `create_market_data_source()`: Massive if `MASSIVE_API_KEY` is non-empty, else simulator |
| `stream.py` | `create_stream_router()`: new router per call; retry, full-state JSON map per version change, `{}` when empty, `: ping` heartbeat |
| `app/tickers.py` | `normalize_ticker`, `ensure_tracked`, `tracked_tickers`, `release_if_unused` (API layer) |

### Guarantees downstream code can rely on

- `start()` returns with the cache primed; a second call raises `RuntimeError`.
- `add_ticker()` returns with the ticker priced (if the provider has a price); idempotent; queued with a warning before `start()`.
- `remove_ticker()` evicts from the cache and bumps the version.
- `stop()` is idempotent; no cache writes after it returns.
- Background loops never die on exceptions; cancellation is propagated.
- Massive: 403 → EOD mode, 429 → backoff ×2 capped at 120 s and reset on success, 401 logged once, missing tickers keep their last price, `RESTClient(retries=0)`.

## Test Suite

**156 tests, all passing; 99% line coverage** (`uv run --extra dev pytest --cov=app`).

| Module | Covers |
|--------|--------|
| `test_models.py` | `PriceUpdate` |
| `test_cache.py` | 4 dp, timestamp 0.0, version on remove, `last_updated`, thread safety |
| `test_simulator.py` | GBM: reproducibility, log-return mean/s.d., empirical correlations, Cholesky at 70 tickers, events, positivity, add/remove sync |
| `test_simulator_source.py` | Simulator lifecycle: start twice, queued adds, no spurious version bumps, aligned timestamps, loop resilience |
| `test_contract.py` | The same contract tests run against **both** sources |
| `test_massive.py` | Plan detection, EOD mode and throttling, backoff, bad key, unknown/transient adds, price fallback chain, in-flight removal |
| `test_stream.py` | Router factory, SSE generator, heartbeat, cancellation, a real ASGI request through FastAPI |
| `test_factory.py` | Source selection from `MASSIVE_API_KEY` |
| `tests/test_tickers.py` | Ticker regex, `Unknown ticker` mapping, tracked set = watchlist ∪ positions |

`tests/market/fakes.py` provides `FakeMassiveClient`, which builds real `massive` SDK model objects (no `MagicMock`).

## Demo

```bash
cd backend
uv run market_data_demo.py
```

## Usage for Downstream Code

See `planning/MARKET_DATA_DESIGN.md` §13 for the lifespan wiring, ticker validation and tracked-set ownership.

```python
from app.market import PriceCache, UnknownTickerError, create_market_data_source, create_stream_router
from app.tickers import TickerError, ensure_tracked, normalize_ticker, release_if_unused, tracked_tickers

cache = PriceCache()
source = create_market_data_source(cache)       # reads MASSIVE_API_KEY; load .env first
await source.start(tracked_tickers(conn))       # cache primed on return
app.include_router(create_stream_router(cache))

ticker = normalize_ticker(" pypl ")             # "PYPL", or TickerError("Invalid ticker")
await ensure_tracked(source, ticker)            # priced on return, or TickerError("Unknown ticker")
cache.get_price(ticker)                         # float | None
await release_if_unused(source, conn, ticker)   # only if on neither watchlist nor positions
await source.stop()
```
