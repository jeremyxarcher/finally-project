# Backend — Developer Guide

## Project Setup

```bash
cd backend
uv sync   # Installs runtime + the "dev" dependency group (pytest, ruff, rich). Python 3.12, pinned by .python-version
```

## Market Data API

The market data subsystem lives in `app/market/`. Use these imports:

```python
from app.market import (
    PriceCache, PriceUpdate, MarketDataSource, UnknownTickerError,
    create_market_data_source, create_stream_router,
)
```

Import from `app.market` only, never from its submodules (tests may). Full design: `planning/MARKET_DATA_DESIGN.md`.

### Core Types

- **`PriceUpdate`** — Immutable dataclass: `ticker`, `price`, `previous_price`, `timestamp`, plus properties `change`, `change_percent`, `direction` ("up"/"down"/"flat"), and `to_dict()` for JSON serialization.

- **`PriceCache`** — Thread-safe in-memory store. Key methods:
  - `update(ticker, price, timestamp=None) -> PriceUpdate` (rounds to 4 dp)
  - `get(ticker) -> PriceUpdate | None`
  - `get_price(ticker) -> float | None`
  - `get_all() -> dict[str, PriceUpdate]`
  - `remove(ticker)` — bumps `version` if the ticker was present
  - `version` property — monotonic counter, increments on every update and effective remove (SSE change detection)
  - `last_updated` property — newest timestamp written, or `None` (for `/api/health`)

- **`MarketDataSource`** — Abstract interface implemented by `SimulatorDataSource` and `MassiveDataSource`. Lifecycle: `start(tickers)` -> `add_ticker()` / `remove_ticker()` -> `stop()`.
  - `name` class attribute: `"simulator"` or `"massive"` (for `/api/health` `market_source`)
  - `start()` primes the cache before returning; calling it twice raises `RuntimeError`
  - `add_ticker()` prices the ticker before returning; idempotent; before `start()` it warns and queues
  - `MassiveDataSource.add_ticker()` raises `UnknownTickerError` if Massive has no data for the symbol
  - The market layer does **not** validate tickers or decide what is tracked — see `app/tickers.py`

- **`app/tickers.py`** (API layer) — `normalize_ticker()` (`^[A-Z.]{1,10}$`, raises `TickerError("Invalid ticker")`), `ensure_tracked()` (maps `UnknownTickerError` to `TickerError("Unknown ticker")`), `tracked_tickers(conn)` (watchlist ∪ positions, for startup), `release_if_unused()` (calls `remove_ticker` only when a ticker is on neither the watchlist nor in positions).

- **`create_market_data_source(cache)`** — Factory. Returns `MassiveDataSource` if `MASSIVE_API_KEY` is set, otherwise `SimulatorDataSource`.

### SSE Streaming

```python
from app.market import create_stream_router

router = create_stream_router(price_cache)  # a new APIRouter per call
# Endpoint: GET /api/stream/prices (text/event-stream)
# Sends "retry: 1000", then one `data:` JSON map of all cached tickers on every cache
# version change (including `{}` when empty), and a ": ping" comment after 15 s idle.
```

### Seed Data

Default tickers: AAPL, GOOGL, MSFT, AMZN, TSLA, NVDA, META, JPM, V, NFLX. Seed prices and per-ticker volatility/drift params are in `app/market/seed_prices.py`.

### Massive mode

`MassiveDataSource` detects the plan at runtime: `snapshot` mode (Starter+, one `get_snapshot_all` per 15 s poll) or `eod` mode (free plan, where snapshots return 403: grouped daily bars refreshed every 15 min). 429 → backoff ×2 capped at 120 s; bad key → logged once. Tests use `tests/market/fakes.py` (`FakeMassiveClient`, built from real SDK models — do not use `MagicMock` snapshots). For anything driven by a background loop, wait with `tests/helpers.py::eventually(cond)` rather than a fixed `sleep` + assert.

## Running Tests

```bash
uv run pytest -v              # All tests
uv run pytest --cov=app       # With coverage
uv run ruff check .           # Lint
uv run ruff format --check .  # Format check (run `uv run ruff format .` to fix)
```

## Demo

```bash
uv run market_data_demo.py   # Live terminal dashboard with simulated prices
```
