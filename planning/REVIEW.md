# Review: PLAN.md and current repo state

Scope: `planning/PLAN.md` (including its uncommitted diff), `planning/MARKET_DATA_SUMMARY.md`, `backend/app/market/`, `backend/tests/`, `.claude/` (agents, commands, settings), `.gitignore`, `backend/pyproject.toml`.

Verification run: `uv run --python 3.12 --extra dev pytest -q` gives 73 passed. `ruff check app/ tests/` is clean. Both were run on Python 3.12. The default `uv` interpreter here is 3.15, and `uv sync` fails there because `watchfiles` (via `uvicorn[standard]`) cannot build against PyO3 0.26 on 3.15. See C13.

The uncommitted PLAN.md diff brings the spec closer to what is implemented (lifespan init, `backend/app/db/`, the JSON map SSE format, response shapes). It is a good direction. The findings below are what is still missing, contradictory or wrong.

---

## Part 1: PLAN.md findings, ranked by severity

### High

**P1. Contradiction on LLM call count (PLAN.md:382 vs :386).**
Line 382 says "There is exactly **one LLM call per chat message**". Line 386 says a malformed response triggers "retry the call once". Choose one. Suggested wording: "one LLM call per chat message, plus at most one retry if the output fails validation."

**P2. Status code for validation errors conflicts with FastAPI's default (PLAN.md:321, :316–318).**
The Errors section says to use FastAPI's default `{"detail": ...}` body and to return 400 for validation failures. FastAPI/Pydantic request-body validation returns 422 by default. Either state that malformed request bodies return 422 and business-rule failures return 400, or add a `RequestValidationError` handler that maps to 400.

**P3. Ticker validity rules are inconsistent and not implementable as written in Massive mode (PLAN.md:164, :321, :326, :158).**
- The Errors section lists "invalid or unknown ticker" as a 400 cause.
- The trade rules auto-add any untracked ticker to the watchlist.
- Line 164 says "Adding a ticker the API doesn't return is rejected with an error." Checking this needs a provider call, which costs 1 of the 5 free-tier calls/min. Also `MassiveDataSource.add_ticker` (`backend/app/market/massive_client.py:66-70`) only appends to the list and does not check anything. The first price then arrives on the next 15-second poll, so a trade on a just-added ticker gets "no price yet, retry" for up to 15 seconds.

Define one rule for what "valid" means (for example, the regex plus a successful snapshot in simulator mode, and a single-ticker snapshot call on add in Massive mode), and state the latency users will see.

**P4. "Already implemented" claim is false (PLAN.md:158).**
The line says unknown tickers matching `^[A-Z.]{1,10}$` are "accepted ... (already implemented)". Nothing in `backend/app/` enforces that regex (grep finds nothing). The simulator accepts any string (`simulator.py:146-152`). Either remove "(already implemented)" or move the regex to the watchlist/trade layer as a requirement.

**P5. Tracked-ticker lifecycle has no owner (PLAN.md:182 vs market code).**
The spec says a ticker removed from the watchlist but still held "keeps it priced". But `MarketDataSource.remove_ticker` unconditionally evicts the ticker from the cache (`interface.py:98-101`, `simulator.py:251-255`, `massive_client.py:72-76`). Nothing in the spec says who reference-counts watchlist plus positions before calling `remove_ticker`. In Massive mode the poll set must also keep held tickers. Add an explicit rule, for example "the portfolio layer calls `remove_ticker` only when a ticker is in neither the watchlist nor the positions table."

**P6. Missing trade-path details that will cause double-spend or inconsistent state (PLAN.md:324–335, :382).**
- Concurrent requests (trade bar clicks, or a chat message that arrives while a manual trade is running) can race on the cash check. SQLite's single transaction does not prevent a check-then-write race across two requests. Specify that all trade execution is serialized, for example with an `asyncio.Lock`.
- An LLM message can contain several trades. Say whether they run sequentially, each validated against the cash and positions left by the previous one, and whether a failed trade stops the rest.
- When a trade on an untracked ticker fails (for example, insufficient cash), is the ticker still added to the watchlist? Say yes or no.
- Ticker removal: if a bought ticker is later fully sold, does it stay on the watchlist?

**P7. Rounding rules are underspecified and the cache loses precision (PLAN.md:329).**
"Cash is rounded to cents" does not say how the cash deduction is computed. Specify `cash -= round(quantity * fill_price, 2)` and that `avg_cost` is stored unrounded or to a fixed precision. Separately, `PriceCache.update` rounds every price to 2 decimal places (`cache.py:141-143`). A price of 0.004 is stored as 0.0 (verified). Any sub-dollar Massive ticker will be wrong. Either store 4 decimals or leave prices unrounded, and state the rule in §6.

**P8. P&L chart is empty on first launch (PLAN.md:237, :521).**
Snapshots are written every 30 seconds and after trades. Nothing says a snapshot is written at startup. The E2E scenario at :521 ("P&L chart has data points") can fail on a fresh start until the first 30-second tick. Add "write one snapshot at startup, after the seed data is loaded."

**P9. LLM failure modes other than malformed JSON are not covered (PLAN.md:386).**
Timeouts, OpenRouter 429/5xx, a missing or invalid `OPENROUTER_API_KEY`, and provider routing failures are not covered. The fallback at :386 only covers validation failure. Specify the response for each (the same fallback with HTTP 200 is probably right) and whether the user message is still stored.

**P10. Cerebras routing is not enforced (PLAN.md:69, :341–345).**
"Cerebras for fast inference" needs OpenRouter provider preferences (provider order, and whether fallbacks are allowed). Without that, OpenRouter may route the request elsewhere. Say which provider is pinned and whether fallbacks are allowed, or point to the cerebras skill as the single source of truth.

### Medium

**P11. The heatmap and table color/percent bases are ambiguous (PLAN.md:424, :426).**
- Heatmap "colored by P&L": is this unrealized P&L % versus average cost (`pnl_percent` in §8), or change since page load?
- Positions table "% change": this is not defined. It is probably `pnl_percent`, but the watchlist column (:422) uses page-load change, so the two could be confused.
Define each column's base explicitly.

**P12. Connection-status states cannot be derived from `EventSource` as written (PLAN.md:37).**
`EventSource` exposes only CONNECTING, OPEN and CLOSED. It reconnects on its own and only goes to CLOSED on a fatal error. Say that `onopen` means green, `onerror` with readyState CONNECTING means yellow, and red means CLOSED or the stream has produced no event for N seconds.

**P13. Watchlist/history/health response shapes are missing (PLAN.md:291–311).**
Response shapes are given for portfolio, history, trade and chat only. Missing: `GET /api/watchlist` (does it include price, change, sparkline data?), `POST /api/watchlist` (what does adding an existing ticker return: 200 idempotent or 409?), `DELETE` of a ticker held in positions (allowed per §6, but say so), and `GET /api/health` (suggest `{"status": "ok"}`, and whether it reports the market source).

**P14. Mock rules need precedence and edge cases (PLAN.md:405–411).**
What happens when a message contains two keywords (for example "buy 5 AAPL and add PYPL")? What is the status of `remove` for a ticker not on the watchlist (failed action, or 404)? Are fractional N values allowed? Specify these, since the E2E tests depend on them.

**P15. Missing database path configuration (PLAN.md:67, :114, :465).**
Docker uses `/app/db`, and local `uv run` from `backend/` would naturally use `../db/finally.db`. §5 has no variable for this. Add something like `FINALLY_DB_PATH` with a default.

**P16. `python-dotenv` is not a declared dependency (PLAN.md:140).**
The spec requires the backend to load `.env` with `python-dotenv` for local runs. `backend/pyproject.toml` does not list it. It only appears transitively in `uv.lock`. Add it as a direct dependency.

**P17. `.gitignore` does not ignore the runtime database (PLAN.md:67, :96, §4 `db/` entry).**
§4 (PLAN.md:102) says `finally.db is gitignored`. The root `.gitignore` only has `db.sqlite3` and `db.sqlite3-journal`. Add `db/finally.db` (and `db/finally.db-journal`/`-wal`, since SQLite WAL mode is likely).

**P18. Dockerfile details are missing (PLAN.md:452–457).**
Say where the frontend build is copied to (for example `/app/static`) and which path FastAPI mounts. Say `uvicorn --host 0.0.0.0 --port 8000`. Consider `uv sync --frozen --no-dev`.

**P19. Massive staleness and failure visibility (PLAN.md:160–166).**
A quiet ticker's `last_trade.timestamp` can be old. A 401 or 429 currently only logs (`massive_client.py:118-121`). The UI never shows that prices have stopped updating. Add: a stale-price indicator on the frontend (for example, no update for more than N seconds), and a status field that the header can show.

**P20. Frontend unit-test framework is unspecified (PLAN.md:503).**
"React Testing Library or similar" is vague. Name the runner (Vitest is the usual pick for Next.js), and add a lint/format step for the frontend to match the backend's `ruff` config.

**P21. Seed price for unknown tickers is random (PLAN.md:158).**
A random $50–$300 start makes E2E assertions on prices for non-default tickers impossible. Say that E2E tests must not assert on specific prices for non-default tickers, or make the seed deterministic when a `SEED` value is set.

### Low

**P22. History downsampling is not specified (PLAN.md:309).** Say how ~500 points are chosen (for example, every Nth snapshot, or time buckets).

**P23. Ticker regex excludes class-share notation used by some feeds (PLAN.md:158).** `BRK.B` passes, `BRK-B` does not. Note whichever form Massive uses.

**P24. "Whenever it has changed" in §6 (PLAN.md:181).** The simulator bumps the version every tick, so in practice this is always. Say "on every cache version change" to match the implementation.

**P25. Process gap: `.claude/agents/` and `.claude/commands/` are untracked (git status).** If the review agent and `/doc-review` are meant for the team, commit them. `.claude/settings.json` is already tracked.

---

## Part 2: Market data code findings, ranked by severity

**C1. Medium: `create_stream_router` registers routes on a module-level router (`stream.py:154`, docstring at `:151`).**
`router` is created once at import (`stream.py:145`), and each call to `create_stream_router` adds another `/api/stream/prices` route to it. Verified: two calls return the same router object with two matching routes. The docstring says the factory avoids globals, which is not true. Fix: create `APIRouter(...)` inside the factory and return it.

**C2. Medium: price precision is lost in the cache (`cache.py:141-143`).**
`round(price, 2)` and `round(previous_price, 2)` destroy sub-cent and sub-dollar precision. Verified: `update('Y', 0.004)` stores 0.0. This also makes `change_percent` a function of rounded values. Round to 4 decimals, or do not round, and document the choice.

**C3. Medium: Massive failures are silent to the user and not rate-aware (`massive_client.py:94-121`).**
A bad key (401) or a rate limit (429) logs an `ERROR` every 15 seconds with no backoff and no state exposed to the API. Tickers missing from the snapshot response are skipped with no log (`:99-109`). Consider exposing a last-successful-poll timestamp and backing off on 429.

**C4. Medium: `MassiveDataSource.add_ticker` does not seed or check the ticker (`massive_client.py:66-70`).**
This is the code side of P3. A newly added ticker has no price until the next poll (up to 15 seconds), and an invalid ticker is accepted silently.

**C5. Low: `_generate_events` swallows cancellation (`stream.py:214-215`).**
`except asyncio.CancelledError:` logs and returns, so the cancellation is not propagated. Log and re-raise.

**C6. Low: `timestamp or time.time()` treats 0.0 as missing (`cache.py:136`).**
Use `timestamp if timestamp is not None else time.time()`.

**C7. Low: `SimulatorDataSource.add_ticker` silently ignores calls before `start()` (`simulator.py:242-248`).**
The `if self._sim:` guard hides misuse. Raise or log a warning.

**C8. Low: `SimulatorDataSource.start()` can be called twice and leaks a task (`simulator.py:219-230`).**
`interface.py:75-79` says calling `start()` twice is undefined behavior. The code does not guard it. Either guard it or raise.

**C9. Low: unknown-ticker validation lives nowhere (`simulator.py:151`).**
`_add_ticker_internal` accepts any key. This connects to P4. Symbol validation should happen before the market layer is called.

**C10. Low: per-tick cents rounding hides small moves.**
`simulator.py:116` rounds to 2 decimals, and the cache rounds again (C2). For low-volatility tickers at $190, many ticks show `flat`. Acceptable for the demo, but worth knowing when tuning `dt`.

**C11. Info: the package is well-structured and tested.**
73 tests pass on Python 3.12, and ruff is clean. The factory, cache and ABC are clean and match `MARKET_DATA_SUMMARY.md`.

**C12. Info: `MARKET_DATA_SUMMARY.md` and `backend/CLAUDE.md` are accurate against the code.** The one exception is the regex claim in PLAN.md (P4).

**C13. Low (environment): `uv sync` fails on a default Python 3.15 interpreter.**
`watchfiles` (via `uvicorn[standard]`) cannot build with PyO3 0.26 on 3.15. `pyproject.toml` allows `>=3.12`. Add a `.python-version` file set to 3.12, or cap `requires-python` to `<3.14`, so students do not hit this.

---

## Part 3: `.claude/` configuration

- `.claude/agents/reviewer.md` is a single sentence with no output format, severity scale, or file-path rule beyond "write to `planning/REVIEW.md`". Consider adding the ranking convention used here.
- `.claude/commands/doc-review.md` is one line. It is fine, but it would benefit from saying where the new section goes (end of file, a `## Review` heading) and whether to keep prior review sections.
- `.claude/settings.json` enables three plugins. That is fine, but confirm they are intended for every contributor.
- `CLAUDE.md` pulls all of `PLAN.md` into every agent's context (`@planning/PLAN.md`). Keep PLAN.md concise, or move the long sections (§8–§12) into referenced docs.

---

## Suggested order of fixes

1. Resolve P1, P2 and P3 together, since they change the API contract.
2. Fix the false "already implemented" claim (P4), and assign ownership of tracked tickers (P5).
3. Fix precision and rounding (C2, P7), and the stream router global (C1). Both are small.
4. Add the missing response shapes and the health/DB-path/dotenv details (P13, P15, P16).
5. Address the remaining medium and low items as the frontend work begins.
