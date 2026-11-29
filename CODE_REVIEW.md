# Code Review: FinAlly repository

Date: 2026-11-28. Commit reviewed: `2abb0aa` (main, clean tree).

## Resolution status (2026-11-29)

All findings are now closed. Most were fixed by PR #2 (`48b2abb`, the MARKET_DATA_DESIGN.md rebuild of `backend/app/market/`), which landed after this review was written; the rest were fixed on branch `claude/intelligent-ramanujan-mact4a`.

| Finding | Status | Where |
|---|---|---|
| R1–R12, R14–R18 | Fixed | PR #2. R10 lives in `app/tickers.py` (`release_if_unused`) |
| R13 Simulator error log flood | Fixed | `simulator.py`: first failure logs a traceback, then one summary line every `ERROR_LOG_EVERY` (120) consecutive failures, and a recovery line |
| T1–T3 | Fixed | PR #2 (`fakes.py` with real SDK models, `test_stream.py`) |
| T4 Timing-based tests | Fixed | `tests/helpers.py::eventually()` replaces fixed sleep-then-assert in the simulator and Massive loop tests |
| T5 Test setup cleanups | Fixed | `event_loop_policy` override and class-level `@pytest.mark.asyncio` removed |
| T6 Format check | Fixed | `ruff format --check` passes and is in the documented checks |
| H1, H2 | Fixed | PR #2 |
| H3 `rich` at runtime | Fixed | Moved to the dev group |
| H4 Dev tools as extras | Fixed | `[dependency-groups] dev`; `uv sync` / `uv run pytest` work, `--no-dev` excludes them; docs updated |
| H5 `.env.example` | Fixed | Added (PLAN.md §5 block) |
| H6 DB gitignore, `db/.gitkeep` | Fixed | Added |
| H7 README "lazy initialization" | Fixed | Reworded to lifespan init |
| H8 Actions pinned to tags | Fixed | Pinned to commit SHAs; review workflow skips drafts and cancels superseded runs |
| H9 Reviewer agent description | Fixed | Description narrowed to plan reviews only |

## 1. Summary

The repository holds one finished component: the market data package in `backend/app/market/` (about 350 statements), its tests, and a large set of planning documents. Nothing else in PLAN.md exists yet. There is no `app/main.py`, database layer, portfolio, watchlist or chat API, LLM integration, frontend, Dockerfile, start/stop scripts or E2E suite.

The market package is cleanly structured, and the simulator works. But **Massive (real data) mode does not work at all**. On every poll, every real snapshot is skipped, and on the free tier the endpoint it calls is not available. Both faults are hidden because the tests use `MagicMock` objects instead of real SDK models.

None of the eight code findings in `planning/REVIEW.md` (C1–C8), which PLAN.md §6 says must be fixed "before building on the package", has been fixed. `planning/MARKET_DATA_DESIGN.md` already contains a verified replacement for every module. **Recommendation: implement MARKET_DATA_DESIGN.md §14 first, then build the rest of the backend on top of it.**

| Severity | Count |
|---|---|
| Critical | 1 |
| High | 3 |
| Medium | 6 |
| Low | 8 |
| Test-suite issues | 6 |
| Tooling / repo hygiene | 9 |

## 2. What was checked, and how

- I read every file under `backend/app/`, `backend/tests/` and `backend/pyproject.toml`, plus `.gitignore`, `.github/workflows/`, `.claude/`, both READMEs and `backend/CLAUDE.md`. I compared the code against PLAN.md §6 and §8.
- Tests: `pytest --cov=app` on Python 3.12.3 gives **73 passed in 1.6 s**, with 91% line coverage. `stream.py` is at **33%**.
- Lint: `ruff check app tests` passes. `ruff format --check` **fails**: 3 test files would be reformatted.
- Massive parsing was checked against real `massive` SDK objects (`TickerSnapshot.from_dict(...)`), not mocks. The script and its output are in finding R1.
- Other claims were checked by running them: 2 dp rounding, the `timestamp=0.0` handling, the duplicate router, `remove()` not bumping the version, and Cholesky stability with 70 tickers (stable).

## 3. Findings

### Critical

**R1. Massive mode never writes a price to the cache.** `backend/app/market/massive_client.py:101-103`

```python
price = snap.last_trade.price
timestamp = snap.last_trade.timestamp / 1000.0   # LastTrade has no .timestamp
```

The SDK's `LastTrade` model has `sip_timestamp` (in **nanoseconds**), `participant_timestamp` and `trf_timestamp`, but no `timestamp`. Each snapshot raises `AttributeError`, which the `except (AttributeError, TypeError)` at `:110` catches and logs as a warning. The result: the cache stays empty, the SSE stream sends nothing, and every trade would fail with "no price yet". Verified with a real model:

```
WARNING Skipping snapshot for AAPL: 'LastTrade' object has no attribute 'timestamp'
cached: None
```

The `/ 1000.0` conversion is also wrong: the value is in ns, so it should be `/ 1e9`. MARKET_DATA_DESIGN.md §3 goes further and uses the *receive* time instead of the exchange time, so that each ticker's timestamps keep increasing, which Lightweight Charts needs. Use that approach.

`test_massive.py::test_timestamp_conversion` asserts the wrong behaviour and passes only because `MagicMock` invents the attribute.

### High

**R2. The free-tier Massive key cannot call the endpoint used.** `massive_client.py:123-128`

`get_snapshot_all` hits `/v2/snapshot/...`, which returns 403 `NOT_AUTHORIZED` on the free (Basic) plan (see `planning/MASSIVE_API.md` §2). The code logs `ERROR Massive poll failed` every 15 s forever. A free-tier user, which PLAN.md §6 treats as the default Massive case, gets no prices even once R1 is fixed. The design doc's snapshot → EOD fallback (§9) handles this. Also pass `retries=0` to `RESTClient`: the SDK retries 429s itself and can use 4 of the 5 free calls per minute on a single poll.

**R3. Prices are rounded to 2 decimals in two places.** `cache.py:36-37` and `simulator.py:116`

PLAN.md §6 requires 4 dp. `PriceCache().update("X", 0.004)` stores `0.0` (verified). A sub-dollar ticker therefore fills trades at the wrong price, and its `change_percent` divides by a rounded value. In the simulator, per-tick moves on a $190 stock are around a cent, so 2 dp makes many ticks `flat` and weakens the flash animation. Store `round(price, 4)` in the cache, and let `step()` return unrounded floats.

**R4. `MassiveDataSource.add_ticker` neither validates nor prices the ticker.** `massive_client.py:66-70`

PLAN.md §6 (Ticker Validation, step 3) requires a single-ticker snapshot on add, a 400 "Unknown ticker" when no data comes back, and an immediate cache write when data does. As written, an invalid symbol is tracked silently, and a valid one has no price for up to 15 s. A trade placed in that window is rejected. The interface also has no way to report "unknown ticker" (the design adds `UnknownTickerError`, §4).

### Medium

**R5. `create_stream_router` adds routes to a module-level router.** `stream.py:17, 20-48` (REVIEW C1)

Each call registers another `/api/stream/prices` on the same global `router`, and the first registered closure wins. Verified: two calls return the *same* object with 2 routes. This breaks any test that builds two apps with different caches. The docstring's claim "without globals" is false. Create the `APIRouter` inside the factory.

**R6. `PriceCache.remove()` does not bump `version`.** `cache.py:59-62`

The SSE loop pushes only on a version change (`stream.py:76`). A removed ticker therefore stays in each client's last payload until the next write. In Massive mode that is 15 s or more, or forever if polls are failing. Verified: `version bumped on remove: False`.

**R7. Massive failures are not handled and not visible.** `massive_client.py:118-121` (REVIEW C3)

- No 429 backoff.
- 401 and 403 log an `ERROR` on every poll.
- Tickers missing from the response are silently ignored.
- No last-successful-poll time is kept, and `/api/health` needs one (PLAN.md §8 `last_price_update`).

PLAN.md §6 specifies doubling backoff capped at 2 min, a single log line for 401, and debug logging for missing tickers.

**R8. The SSE generator swallows cancellation.** `stream.py:86-87` (REVIEW C5)

`except asyncio.CancelledError:` logs and returns. Swallowing `CancelledError` in an async generator can stall uvicorn's shutdown and hide task cancellation. Log, then `raise`.

**R9. `SimulatorDataSource` lifecycle guards are missing.** `simulator.py:219-230, 242-249` (REVIEW C7, C8)

- A second `start()` creates a second loop task and orphans the first, so two writers step different simulators into one cache.
- `add_ticker()` before `start()` is silently dropped, because of the `if self._sim:` guard. With PLAN's lifespan ordering (register watchlist ∪ positions, then start), a ticker added during startup would never be priced.

PLAN.md §6 requires `start()` to raise on a second call, and `add_ticker()` before `start()` to warn (the design also queues the ticker).

**R10. The trade-path contract has no implementation home yet.**

PLAN.md §6 puts the tracked-set rule (watchlist ∪ positions; call `remove_ticker` only when a ticker leaves both) in the watchlist/portfolio layer. Meanwhile `remove_ticker` always evicts from the cache (`simulator.py:254`, `massive_client.py:75`). This is correct, but it means any future caller that skips the reference check removes the price of a held position, and that position then cannot be sold or valued. Put the rule behind one helper (for example `untrack_if_unused(ticker)`) and test it, rather than relying on each route to remember it.

### Low

**R11. `timestamp or time.time()` treats `0.0` as missing.** `cache.py:30` (REVIEW C6). Use `timestamp if timestamp is not None else time.time()`. Verified: `update(..., timestamp=0.0)` stores the current time.

**R12. The poller reads a shared list from a worker thread.** `massive_client.py:97, 127`

`_fetch_snapshots` runs in `asyncio.to_thread` and reads `self._tickers` while the event loop may `append` to it (`:69`). It is harmless under the GIL today, but fragile. Capture `tickers = list(self._tickers)` on the loop and pass it in.

**R13. Simulator error logging can flood.** `simulator.py:268-269`

A persistent exception in `step()` (for example a non-positive-definite correlation matrix after a future parameter change) logs a full traceback every 500 ms. Rate-limit the log, or log once and then count.

**R14. No SSE keep-alive.** `stream.py:69-85`

When the version stays the same (Massive polls failing), the connection carries no bytes. Proxies and App Runner may close idle connections. Send a `: ping\n\n` comment every ~15 s. This also lets the client tell "connected but stale" from "dead", which PLAN.md §2's yellow state needs.

**R15. The simulator uses the global RNGs.** `simulator.py:84, 105-107, 151`

`np.random.standard_normal` and `random.*` cannot be seeded per instance, so the simulator tests are non-deterministic. Accept an optional `np.random.Generator`.

**R16. The default-ticker seed price is evaluated eagerly.** `simulator.py:151`

`SEED_PRICES.get(t, random.uniform(...))` draws a random number even for known tickers. This is harmless, but it consumes RNG state, which matters once R15 is fixed.

**R17. Shared parameter dicts.** `simulator.py:152`

Known tickers get the `TICKER_PARAMS` dict object itself, not a copy, so any later mutation would change the module constant. Copy it, as is already done for `DEFAULT_PARAMS`.

**R18. The interface docstring and the code disagree.** `interface.py:28-31`

The docstring says "calling `start()` twice is undefined behaviour", but PLAN.md now requires it to raise. Update it together with R9.

## 4. Tests

**T1. The mocks hide the SDK's real shape.** This is the root cause of R1. `test_massive.py:22-29` builds `MagicMock` snapshots, which accept any attribute. Build fixtures with `TickerSnapshot.from_dict({...})`, using real JSON field names (`lastTrade.p`, `lastTrade.t`), as MARKET_DATA_DESIGN.md §12.1 does.

**T2. Three tests lock in buggy behaviour and must change with the fixes:**
- `test_cache.py::test_price_rounding` (2 dp, R3)
- `test_simulator.py::test_prices_rounded_to_two_decimals` (R3)
- `test_massive.py::test_timestamp_conversion` (ms assumption, R1)

**T3. The SSE endpoint is untested.** `stream.py` has 33% coverage. Nothing covers the `retry:` line, the payload format that the frontend depends on, push-on-version-change, or disconnect handling. Drive `_generate_events` with a fake `Request`, or use `httpx.AsyncClient` with a short read.

**T4. Timing-based tests.** For example `test_simulator_source.py::test_custom_update_interval` expects more than 2 updates in 50 ms. These can flake on a loaded CI runner. Use wider margins, or poll for the condition with a timeout.

**T5. Small cleanups in the test setup:**
- `conftest.py` overrides `event_loop_policy` with `asyncio.DefaultEventLoopPolicy`, which is deprecated in 3.14 and redundant here.
- `@pytest.mark.asyncio` on the classes is redundant with `asyncio_mode = "auto"`.

**T6. Format check fails.** `ruff format --check` fails on `test_models.py`, `test_simulator.py` and `test_simulator_source.py`. Run `ruff format`, and add `ruff format --check` to the documented checks.

## 5. Tooling, configuration and repo hygiene

| # | Issue | Where | Fix |
|---|---|---|---|
| H1 | No `backend/.python-version`. PLAN.md §4 requires 3.12, because newer interpreters fail to build `watchfiles` | `backend/` | Add a file containing `3.12` |
| H2 | `python-dotenv` is not a direct dependency (it is only in the lockfile, transitively) | `pyproject.toml:7-13` | Add it (PLAN.md §4, §5) |
| H3 | `rich` is a runtime dependency, but only `market_data_demo.py` uses it | `pyproject.toml:12` | Move it to dev |
| H4 | Dev tools are `[project.optional-dependencies]`, so `backend/README.md`'s `uv sync --dev` does **not** install pytest or ruff. PLAN.md §11's `uv sync --no-dev` assumes `[dependency-groups]` | `pyproject.toml:15-21`, `backend/README.md:25,48` | Move them to `[dependency-groups] dev = [...]`. Then `uv sync` and `uv run pytest` work, and `--no-dev` means what it says. Update `backend/CLAUDE.md`'s `--extra dev` commands to match |
| H5 | The root README says `cp .env.example .env`, but `.env.example` does not exist | `README.md:30` | Commit `.env.example` (the PLAN.md §5 block) |
| H6 | The runtime DB is not gitignored, and `db/.gitkeep` is missing (PLAN.md §4) | `.gitignore` | Add `db/*.db`, `db/*.db-journal`, `db/*.db-wal`, `db/*.db-shm`. Create `db/.gitkeep` |
| H7 | The root README says "SQLite with lazy initialization". PLAN.md §7 specifies initialization in the lifespan hook | `README.md:22` | Reword |
| H8 | GitHub Actions are pinned to tags (`actions/checkout@v4`, `claude-code-action@v1`), not commit SHAs. The review workflow runs on every `synchronize`, which costs a review per push | `.github/workflows/*.yml` | Pin to SHAs. Consider `paths:` filters or a label gate |
| H9 | `.claude/agents/reviewer.md` reviews only PLAN.md and writes to `planning/REVIEW.md`, on `haiku`. It is not suitable as a code reviewer despite its "comprehensive review" description | `.claude/agents/reviewer.md` | Narrow the description, or add a separate code-review agent |

## 6. Status of `planning/REVIEW.md` code findings

| ID | Finding | Status | This report |
|---|---|---|---|
| C1 | Module-level router in `create_stream_router` | Open | R5 |
| C2 | 2 dp cache rounding | Open | R3 |
| C3 | Massive failures silent, no backoff | Open | R7 |
| C4 | `add_ticker` neither validates nor seeds the price | Open | R4 |
| C5 | `CancelledError` swallowed | Open | R8 |
| C6 | `timestamp or time.time()` | Open | R11 |
| C7 | `add_ticker` before `start()` silently ignored | Open | R9 |
| C8 | `start()` twice leaks a task | Open | R9 |
| C9 | No ticker validation anywhere | Open (belongs in the API layer, not built yet) | R10 |
| C10 | Simulator per-tick 2 dp rounding | Open | R3 |
| C13 | `uv sync` fails on Python 3.15 | Open | H1 |

R1, R2, R6 and R12–R17 are new in this report. R1 and R2 are recorded in `MASSIVE_API.md` and fixed in `MARKET_DATA_DESIGN.md`, but they are not in `REVIEW.md`, and the code still has them.

## 7. What is good

- Clear separation: sources write, everything else reads the cache. The ABC is small, and the factory is trivial to test.
- The GBM maths is correct (Itô-corrected drift, correct `dt` for 500 ms in trading-year units). The Cholesky-correlated draws are well commented, and the matrix stays positive definite with 70 mixed tickers.
- `PriceUpdate` is a frozen, slotted dataclass, and its derived fields are computed rather than stored.
- The blocking SDK call is correctly moved off the event loop with `asyncio.to_thread`.
- `stop()` is idempotent on both sources, and the simulator loop survives exceptions.
- The planning docs are unusually thorough. `MARKET_DATA_DESIGN.md` includes complete, prototype-verified code for every fix above.

## 8. Recommended order of work

1. Replace `backend/app/market/` with the MARKET_DATA_DESIGN.md target modules, and rewrite the tests listed in its §14.3 (this fixes R1–R9, R11, R12, R18 and T1–T2). Run `ruff format`.
2. Fix the project setup (H1–H6) before other agents start adding dependencies.
3. Build `app/main.py` (lifespan: DB init → register watchlist ∪ positions → `start()` → first snapshot), then `app/db/` and the ticker-validation helper. Put the tracked-set rule behind one function (R10).
4. Add SSE tests (T3) and a keep-alive (R14) before the frontend starts consuming the stream.
5. Then build portfolio/trade (with the process-wide `asyncio.Lock`), watchlist, chat/LLM, the frontend, Docker and the E2E suite, as in PLAN.md.
