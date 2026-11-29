# Market Simulator: Approach and Code Structure

The default market data source, used whenever `MASSIVE_API_KEY` is not set. It makes believable, live-looking prices with no network, no API key and no cost. It implements the `MarketDataSource` interface in `MARKET_INTERFACE.md`, so the rest of the app cannot tell it apart from real data.

The simulator already exists (`backend/app/market/simulator.py`, `seed_prices.py`). This document describes the model, the code structure, and the small set of changes needed (§8).

---

## 1. Goals

| Goal | How |
|---|---|
| Prices look like real stocks | Geometric Brownian motion (GBM): log-normal, always positive, percentage moves scale with price |
| The screen feels alive | A tick every 500 ms; each ticker has its own volatility |
| Tickers move together like a market | Sector-correlated random draws (Cholesky decomposition) |
| Some drama | Rare random "events": a sudden 2–5% jump on one ticker |
| Realistic starting point | Seed prices near real levels (AAPL ~$190, NVDA ~$800, ...) |
| Any symbol works | Unknown tickers get a random $50–$300 seed and default parameters |
| Zero dependencies | In-process asyncio task, `numpy` only |

Non-goals: order books, bid/ask spreads, volume, market hours, mean reversion, fundamentals. The simulator runs 24/7 at the same pace.

---

## 2. The model

### 2.1 Geometric Brownian motion

Each tick, for every ticker:

```
S(t+dt) = S(t) · exp( (μ − σ²/2)·dt + σ·√dt·Z )
```

| Symbol | Meaning | Source |
|---|---|---|
| `S(t)` | current price | simulator state |
| `μ` | annualised drift (expected return) | `TICKER_PARAMS[t]["mu"]` |
| `σ` | annualised volatility | `TICKER_PARAMS[t]["sigma"]` |
| `dt` | tick length as a fraction of a trading year | `0.5 / (252 × 6.5 × 3600) ≈ 8.48e-8` |
| `Z` | standard normal draw, **correlated** across tickers (§2.2) | numpy |

Why GBM: the exponent keeps prices positive. A move is a percentage of the price, so $800 NVDA and $195 JPM behave alike in relative terms. The `−σ²/2` term makes `μ` the true expected growth rate. This is the standard textbook stock model (Black–Scholes uses the same one).

**Time scale.** `dt` treats one wall-clock second as one second of trading time, so a simulated "trading year" takes 1,638 hours of running. At this scale drift is invisible. Volatility is what the user sees:

| Ticker | σ | 1-tick s.d. | in $ at seed | 1-hour s.d. |
|---|---|---|---|---|
| V | 0.17 | 0.0050% | $0.014 | 0.42% |
| JPM | 0.18 | 0.0052% | $0.010 | 0.44% |
| MSFT | 0.20 | 0.0058% | $0.025 | 0.49% |
| AAPL | 0.22 | 0.0064% | $0.012 | 0.54% |
| GOOGL | 0.25 | 0.0073% | $0.013 | 0.62% |
| AMZN | 0.28 | 0.0082% | $0.015 | 0.69% |
| META | 0.30 | 0.0087% | $0.044 | 0.74% |
| NFLX | 0.35 | 0.0102% | $0.061 | 0.86% |
| NVDA | 0.40 | 0.0116% | $0.093 | 0.99% |
| TSLA | 0.50 | 0.0146% | $0.036 | 1.24% |

(Computed from the current parameters: `σ·√dt` per tick, `σ·√(3600/5,896,800)` per hour.)

Moves of about a cent per tick are why prices must **not** be rounded to cents inside the simulator. With cents rounding, many ticks of a $190 stock show `flat` and the flash animation stays quiet (REVIEW.md C10). The cache stores 4 decimal places (§8).

### 2.2 Correlated moves

Real stocks in the same sector move together. The simulator builds an `n × n` correlation matrix `C` from sector groups. Its Cholesky factor `L` (`C = L·Lᵀ`) turns independent normals into correlated ones:

```
z_indep ~ N(0, I)        # n independent standard normals
z_corr  = L · z_indep    # now Cov(z_corr) = C
```

Pairwise correlation (`seed_prices.py`):

| Pair | ρ |
|---|---|
| Both in tech (AAPL, GOOGL, MSFT, AMZN, META, NVDA, NFLX) | 0.6 (`INTRA_TECH_CORR`) |
| Both in finance (JPM, V) | 0.5 (`INTRA_FINANCE_CORR`) |
| Either is TSLA | 0.3 (`TSLA_CORR`, "does its own thing") |
| Anything else, including unknown tickers | 0.3 (`CROSS_GROUP_CORR`) |
| Diagonal | 1.0 |

The matrix is rebuilt (`O(n³)`, trivial for n < 100) whenever a ticker is added or removed. **It stays positive-definite at any size.** Checked with the 10 defaults plus 60 unknown tickers: the smallest eigenvalue is 0.40. This holds because every off-diagonal value is at most 0.6 and the groups are blocks. `np.linalg.cholesky` therefore will not raise as the watchlist grows. If anyone adds new groups or larger correlations, keep this check in the tests.

With one ticker there is nothing to correlate, and `L` is `None` (independent draw).

### 2.3 Random events

After the GBM step, each ticker has probability `p = 0.001` per tick of a shock:

```
S ← S · (1 ± U(0.02, 0.05))      # sign is 50/50
```

With 10 tickers at 2 ticks/s, that is 0.02 events per second: **about one event every 50 s** somewhere on the board. A shock is a permanent level shift (the walk carries on from the new price). At 4–10× the hourly s.d., it stands out on a sparkline. Events are logged at DEBUG level.

### 2.4 Seeds and parameters

```python
SEED_PRICES = {"AAPL": 190.0, "GOOGL": 175.0, "MSFT": 420.0, "AMZN": 185.0, "TSLA": 250.0,
               "NVDA": 800.0, "META": 500.0, "JPM": 195.0, "V": 280.0, "NFLX": 600.0}
TICKER_PARAMS = {"AAPL": {"sigma": 0.22, "mu": 0.05}, ...}     # table in §2.1
DEFAULT_PARAMS = {"sigma": 0.25, "mu": 0.05}                    # any other ticker
```

An unknown ticker (for example `PYPL` added through chat) gets a seed drawn from `uniform(50, 300)` and `DEFAULT_PARAMS`. It joins the correlation matrix at ρ = 0.3 against everything. Because the seed is random, **tests must not assert specific prices for non-default tickers** (PLAN.md §6).

Prices restart from the seeds on every app restart. Nothing is persisted. A held position's P&L therefore jumps on restart, which is acceptable for a demo.

---

## 3. Code structure

```
backend/app/market/
├── seed_prices.py   # Data only: SEED_PRICES, TICKER_PARAMS, DEFAULT_PARAMS,
│                    # CORRELATION_GROUPS, correlation constants
├── simulator.py     # GBMSimulator (pure math, sync, no I/O)
│                    # SimulatorDataSource (async adapter: MarketDataSource ↔ GBMSimulator ↔ PriceCache)
├── interface.py     # MarketDataSource ABC
├── cache.py         # PriceCache (the simulator's only output)
└── factory.py       # picks SimulatorDataSource when MASSIVE_API_KEY is empty
```

Two layers, kept apart on purpose:

```
          ┌───────────────────────────────────────────┐
          │ SimulatorDataSource (async, owns the task) │   lifecycle, cache writes, logging
          │   start / stop / add_ticker / remove_ticker│
          └───────────────┬───────────────────────────┘
                          │ step() every 0.5 s
          ┌───────────────▼───────────────────────────┐
          │ GBMSimulator (sync, deterministic given RNG)│  math only: prices, params, Cholesky
          │   step() / add_ticker / remove_ticker / get_price │
          └────────────────────────────────────────────┘
```

`GBMSimulator` can be tested with no event loop and no cache. With a seeded RNG, every step is reproducible. `SimulatorDataSource` holds no maths at all.

### 3.1 `GBMSimulator`

```python
class GBMSimulator:
    TRADING_SECONDS_PER_YEAR = 252 * 6.5 * 3600          # 5,896,800
    DEFAULT_DT = 0.5 / TRADING_SECONDS_PER_YEAR          # ≈ 8.48e-8

    def __init__(self, tickers: list[str], dt: float = DEFAULT_DT,
                 event_probability: float = 0.001,
                 rng: np.random.Generator | None = None) -> None:
        self._rng = rng or np.random.default_rng()
        self._tickers: list[str] = []                    # order = row order of the matrix
        self._prices: dict[str, float] = {}
        self._params: dict[str, dict[str, float]] = {}
        self._cholesky: np.ndarray | None = None
        for t in tickers:
            self._add_ticker_internal(t)                 # no rebuild per ticker...
        self._rebuild_cholesky()                         # ...one rebuild at the end

    def step(self) -> dict[str, float]:
        """Advance every ticker one tick. Returns {ticker: price}, unrounded. Hot path."""
        n = len(self._tickers)
        if n == 0:
            return {}
        z = self._rng.standard_normal(n)
        if self._cholesky is not None:
            z = self._cholesky @ z
        out: dict[str, float] = {}
        for i, t in enumerate(self._tickers):
            mu, sigma = self._params[t]["mu"], self._params[t]["sigma"]
            self._prices[t] *= math.exp((mu - 0.5 * sigma**2) * self._dt
                                        + sigma * math.sqrt(self._dt) * z[i])
            if self._rng.random() < self._event_prob:
                shock = self._rng.uniform(0.02, 0.05) * self._rng.choice((-1.0, 1.0))
                self._prices[t] *= 1.0 + shock
                logger.debug("Random event on %s: %+.1f%%", t, shock * 100)
            out[t] = self._prices[t]
        return out

    def add_ticker(self, ticker: str) -> None       # no-op if present; rebuilds Cholesky
    def remove_ticker(self, ticker: str) -> None    # no-op if absent; rebuilds Cholesky
    def get_price(self, ticker: str) -> float | None
    def get_tickers(self) -> list[str]

    def _add_ticker_internal(self, ticker: str) -> None:
        if ticker in self._prices:
            return
        self._tickers.append(ticker)
        self._prices[ticker] = SEED_PRICES.get(ticker) or float(self._rng.uniform(50.0, 300.0))
        self._params[ticker] = dict(TICKER_PARAMS.get(ticker, DEFAULT_PARAMS))

    def _rebuild_cholesky(self) -> None:
        n = len(self._tickers)
        if n <= 1:
            self._cholesky = None
            return
        corr = np.eye(n)
        for i in range(n):
            for j in range(i + 1, n):
                corr[i, j] = corr[j, i] = self._pairwise_correlation(self._tickers[i], self._tickers[j])
        self._cholesky = np.linalg.cholesky(corr)

    @staticmethod
    def _pairwise_correlation(t1: str, t2: str) -> float:
        if "TSLA" in (t1, t2):
            return TSLA_CORR
        tech, fin = CORRELATION_GROUPS["tech"], CORRELATION_GROUPS["finance"]
        if t1 in tech and t2 in tech:
            return INTRA_TECH_CORR
        if t1 in fin and t2 in fin:
            return INTRA_FINANCE_CORR
        return CROSS_GROUP_CORR
```

All randomness comes from **one injected `np.random.Generator`**. That covers the normals, the event coin flips, the shock sizes and the unknown-ticker seeds. Today the code mixes the global `np.random` and the `random` module, so a run cannot be reproduced. With `rng=np.random.default_rng(42)`, tests can assert exact paths.

### 3.2 `SimulatorDataSource`

```python
class SimulatorDataSource(MarketDataSource):
    name: ClassVar[str] = "simulator"

    def __init__(self, price_cache: PriceCache, update_interval: float = 0.5,
                 event_probability: float = 0.001,
                 rng: np.random.Generator | None = None) -> None:
        self._cache = price_cache
        self._interval = update_interval
        self._event_prob = event_probability
        self._rng = rng
        self._sim: GBMSimulator | None = None
        self._task: asyncio.Task | None = None
        self._pending: list[str] = []               # add_ticker() calls made before start()

    async def start(self, tickers: list[str]) -> None:
        if self._sim is not None:
            raise RuntimeError("SimulatorDataSource.start() called twice")
        all_tickers = list(dict.fromkeys([*tickers, *self._pending]))
        self._pending.clear()
        self._sim = GBMSimulator(all_tickers, event_probability=self._event_prob, rng=self._rng)
        now = time.time()
        for t in all_tickers:                        # prime the cache: SSE has data at once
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
            return
        self._sim.add_ticker(ticker)
        self._cache.update(ticker, self._sim.get_price(ticker))   # tradeable immediately

    async def remove_ticker(self, ticker: str) -> None:
        if self._sim is not None:
            self._sim.remove_ticker(ticker)
        if ticker in self._pending:
            self._pending.remove(ticker)
        self._cache.remove(ticker)

    def get_tickers(self) -> list[str]:
        return self._sim.get_tickers() if self._sim else list(self._pending)

    async def _run_loop(self) -> None:
        while True:
            try:
                now = time.time()
                for t, price in self._sim.step().items():
                    self._cache.update(t, price, now)    # one timestamp per tick
            except Exception:
                logger.exception("Simulator step failed")  # never kill the loop
            await asyncio.sleep(self._interval)
```

Concurrency notes:
- `step()`, `add_ticker()` and `remove_ticker()` all run on the event loop thread, and none of them awaits partway through. They therefore never interleave, and the GBM state needs no lock. Do not move `step()` into `asyncio.to_thread`. It takes microseconds, and moving it would introduce races with add/remove.
- `PriceCache` has its own lock, because SSE readers and the trade engine read it from other coroutines (and possibly threads).
- One `now` per tick gives every ticker in a payload the same timestamp, which keeps the frontend's per-tick charts aligned.

---

## 4. Data flow per tick

```
every 0.5 s  _run_loop
   └─ GBMSimulator.step()
        ├─ z = L · N(0, I)                 correlated draws
        ├─ S_i *= exp(drift + σ√dt·z_i)     GBM
        └─ maybe S_i *= 1 ± U(2%, 5%)        event
   └─ cache.update(t, S_t, now) for each t    rounds to 4 dp, sets previous_price, version += n
                    ▼
SSE generator (every 0.5 s) sees a new version → one data: line with all tickers
                    ▼
frontend: flash green/red by direction, append to sparkline buffer (cap 1,000)
```

The simulator loop and the SSE loop both run at 0.5 s but are not synchronised. The SSE generator sends whatever is newest. If a tick is skipped, the next payload simply shows the next price. Each payload is a full state, so the frontend loses nothing.

---

## 5. Configuration knobs

All are constructor arguments with defaults. There are no new environment variables.

| Knob | Default | Effect |
|---|---|---|
| `update_interval` | 0.5 s | tick cadence (PLAN.md §6) |
| `dt` | 0.5 / 5,896,800 | volatility per tick. Raise it to make prices move faster without changing the tick rate |
| `event_probability` | 0.001 | shocks per ticker per tick. `0` gives calm tests |
| `rng` | `default_rng()` | pass a seeded generator for reproducible tests |
| `SEED_PRICES`, `TICKER_PARAMS`, groups | `seed_prices.py` | edit the data, not the code |

If you change `update_interval`, change `dt` to match (`dt = update_interval / TRADING_SECONDS_PER_YEAR`). Otherwise the per-second volatility changes.

---

## 6. Behaviour the rest of the app relies on

1. After `start(tickers)` returns, every ticker is in the cache (seed price, `direction = "flat"`).
2. After `add_ticker(t)` returns, `t` is in the cache. A buy can fill straight away.
3. Any `^[A-Z.]{1,10}$` symbol is accepted. The simulator never raises `UnknownTickerError`. Validation happens in the API layer (`MARKET_INTERFACE.md` §6).
4. `remove_ticker(t)` removes `t` from the cache. The portfolio layer calls it only when `t` is in neither the watchlist nor positions.
5. Prices are always > 0. In the worst case a −5% shock multiplies the price by 0.95, and GBM cannot cross zero.
6. The loop survives exceptions. One bad step logs a stack trace, and the next tick carries on.
7. Re-adding a removed ticker gives it a new seed: the default seed for known tickers, a new random one for others.

---

## 7. Tests (`backend/tests/market/`)

`GBMSimulator` (sync, seeded RNG):
- With `event_probability=0` and a seeded RNG, two simulators produce identical paths.
- All prices stay > 0 over 100,000 steps with high σ.
- **GBM statistics:** with `dt=1/252`, `σ=0.2`, `μ=0.05` and events off, the log-returns over many steps have mean ≈ `(μ−σ²/2)·dt` and s.d. ≈ `σ·√dt` (within tolerance).
- **Correlation:** the empirical correlation of log-returns for AAPL/MSFT is ≈ 0.6, JPM/V ≈ 0.5, and AAPL/TSLA ≈ 0.3.
- With `event_probability=1`, every step includes a move of 2–5% (beyond what GBM noise could produce).
- The Cholesky factor builds for 10 defaults plus 60 unknown tickers. One ticker gives `None`. Zero tickers make `step()` return `{}`.
- Adding or removing tickers keeps `_tickers`, `_prices`, `_params` and the matrix size in sync.
- Unknown tickers get a seed in [50, 300] and `DEFAULT_PARAMS`. Do not assert the exact value.
- `step()` returns unrounded floats.

`SimulatorDataSource` (async):
- The contract tests shared with Massive (`MARKET_INTERFACE.md` §9).
- `start()` twice → `RuntimeError`.
- `add_ticker` before `start` logs a warning, and the ticker is priced after `start`.
- After a few intervals (use `update_interval=0.01`), `cache.version` has increased and prices have moved.
- `stop()` cancels the task, and the version is unchanged afterwards.

---

## 8. Changes against the current code

| # | Current | Target | Why |
|---|---|---|---|
| C8 | `start()` can be called twice and leaks a task | `RuntimeError` | REVIEW.md C8, PLAN.md §6 |
| C7 | `add_ticker` before `start()` is silently ignored | Warn and queue for `start()` | REVIEW.md C7, PLAN.md §6 |
| C10 | `step()` returns `round(price, 2)` | Unrounded; the cache rounds to 4 dp | Per-tick moves are about a cent, and 2 dp hides them |
| S1 | Randomness from global `np.random` and `random` | One injected `np.random.Generator` | Reproducible tests |
| S2 | `cache.update(ticker, price)` stamps each ticker separately | One `now` per tick | Aligned timestamps per payload |
| S3 | `add_ticker` on an existing ticker still rewrites the cache | Early return | No spurious version bump |
| S4 | No `name` attribute | `name = "simulator"` | `/api/health` `market_source` |
| S5 | `TICKER_PARAMS.get(ticker, dict(DEFAULT_PARAMS))` shares the dict for known tickers | `dict(TICKER_PARAMS.get(...))` | Per-ticker params can be changed safely |

None of these change the maths or the seed data. The existing GBM and correlation tests should keep passing. Only the tests that relied on 2 dp rounding or on the global RNG need updating.
