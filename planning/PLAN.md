# FinAlly — AI Trading Workstation

## Project Specification

## 1. Vision

FinAlly (Finance Ally) is a visually stunning AI-powered trading workstation that streams live market data, lets users trade a simulated portfolio, and integrates an LLM chat assistant that can analyze positions and execute trades on the user's behalf. It looks and feels like a modern Bloomberg terminal with an AI copilot.

This is the capstone project for an agentic AI coding course. It is built entirely by Coding Agents demonstrating how orchestrated AI agents can produce a production-quality full-stack application. Agents interact through files in `planning/`.

## 2. User Experience

### First Launch

The user runs a single Docker command (or a provided start script) and opens `http://localhost:8000` in their browser. No login, no signup. They immediately see:

- A watchlist of 10 default tickers with live-updating prices in a grid
- $10,000 in virtual cash
- A dark, data-rich trading terminal aesthetic
- An AI chat panel ready to assist

### What the User Can Do

- **Watch prices stream** — prices flash green (uptick) or red (downtick) with subtle CSS animations that fade
- **View sparkline mini-charts** — price action beside each ticker in the watchlist, accumulated on the frontend from the SSE stream since page load (sparklines fill in progressively)
- **Click a ticker** to see a larger detailed chart in the main chart area
- **Buy and sell shares** — market orders only, instant fill at current price, no fees, no confirmation dialog
- **Monitor their portfolio** — a heatmap (treemap) showing positions sized by weight and colored by P&L, plus a P&L chart tracking total portfolio value over time
- **View a positions table** — ticker, quantity, average cost, current price, unrealized P&L, P&L % vs average cost
- **Chat with the AI assistant** — ask about their portfolio, get analysis, and have the AI execute trades and manage the watchlist through natural language
- **Manage the watchlist** — add/remove tickers manually or via the AI chat

### Visual Design

- **Dark theme**: backgrounds around `#0d1117` or `#1a1a2e`, muted gray borders, no pure black
- **Price flash animations**: brief green/red background highlight on price change, fading over ~500ms via CSS transitions
- **Connection status indicator**: a small colored dot visible in the header, derived from `EventSource` state:
  - green — `onopen` fired and a message arrived within the last 60s
  - yellow — `onerror` fired and `readyState` is `CONNECTING` (the browser is retrying), or the stream is open but no message has arrived for 60s (stale prices, e.g. Massive rate-limited)
  - red — `readyState` is `CLOSED` (fatal error; the frontend recreates the `EventSource` after 5s)
- **Professional, data-dense layout**: inspired by Bloomberg/trading terminals — every pixel earns its place
- **Responsive but desktop-first**: optimized for wide screens, functional on tablet

### Color Scheme
- Accent Yellow: `#ecad0a`
- Blue Primary: `#209dd7`
- Purple Secondary: `#753991` (submit buttons)

## 3. Architecture Overview

### Single Container, Single Port

```
┌─────────────────────────────────────────────────┐
│  Docker Container (port 8000)                   │
│                                                 │
│  FastAPI (Python/uv)                            │
│  ├── /api/*          REST endpoints             │
│  ├── /api/stream/*   SSE streaming              │
│  └── /*              Static file serving         │
│                      (Next.js export)            │
│                                                 │
│  SQLite database (volume-mounted)               │
│  Background task: market data polling/sim        │
└─────────────────────────────────────────────────┘
```

- **Frontend**: Next.js with TypeScript, built as a static export (`output: 'export'`), served by FastAPI as static files
- **Backend**: FastAPI (Python), managed as a `uv` project
- **Database**: SQLite, single file at `db/finally.db`, volume-mounted for persistence
- **Real-time data**: Server-Sent Events (SSE) — simpler than WebSockets, one-way server→client push, works everywhere
- **AI integration**: LiteLLM → OpenRouter (Cerebras for fast inference), with structured outputs for trade execution
- **Market data**: Environment-variable driven — simulator by default, real data via Massive API if key provided

### Why These Choices

| Decision | Rationale |
|---|---|
| SSE over WebSockets | One-way push is all we need; simpler, no bidirectional complexity, universal browser support |
| Static Next.js export | Single origin, no CORS issues, one port, one container, simple deployment |
| SQLite over Postgres | No auth = no multi-user = no need for a database server; self-contained, zero config |
| Single Docker container | Students run one command; no docker-compose for production, no service orchestration |
| uv for Python | Fast, modern Python project management; reproducible lockfile; what students should learn |
| Market orders only | Eliminates order book, limit order logic, partial fills — dramatically simpler portfolio math |

---

## 4. Directory Structure

```
finally/
├── frontend/                 # Next.js TypeScript project (static export)
├── backend/                  # FastAPI uv project (Python)
│   └── app/db/               # Schema definitions, seed data, init logic
├── planning/                 # Project-wide documentation for agents
│   ├── PLAN.md               # This document
│   └── ...                   # Additional agent reference docs
├── scripts/
│   ├── start_mac.sh          # Launch Docker container (macOS/Linux)
│   ├── stop_mac.sh           # Stop Docker container (macOS/Linux)
│   ├── start_windows.ps1     # Launch Docker container (Windows PowerShell)
│   └── stop_windows.ps1      # Stop Docker container (Windows PowerShell)
├── test/                     # Playwright E2E tests + docker-compose.test.yml
├── db/                       # Volume mount target (SQLite file lives here at runtime)
│   └── .gitkeep              # Directory exists in repo; db/*.db, *.db-journal, *.db-wal, *.db-shm are gitignored
├── Dockerfile                # Multi-stage build (Node → Python)
├── docker-compose.yml        # Optional convenience wrapper
├── .env                      # Environment variables (gitignored, .env.example committed)
└── .gitignore
```

### Key Boundaries

- **`frontend/`** is a self-contained Next.js project. It knows nothing about Python. It talks to the backend via `/api/*` endpoints and `/api/stream/*` SSE endpoints. Internal structure is up to the Frontend Engineer agent.
- **`backend/`** is a self-contained uv project with its own `pyproject.toml`. It owns all server logic including database initialization, schema, seed data, API routes, SSE streaming, market data, and LLM integration. Internal structure is up to the Backend/Market Data agents. It pins Python 3.12 with a `backend/.python-version` file (newer interpreters fail to build `watchfiles`), and declares `python-dotenv` as a direct dependency.
- **`backend/app/db/`** contains schema SQL definitions and seed logic (alongside the existing `backend/app/market/` package). The backend initializes the database at startup (FastAPI lifespan hook), creating tables and seeding default data if the SQLite file doesn't exist or is empty.
- **`db/`** at the top level is where the SQLite file (`db/finally.db`) lives for local, non-Docker runs. In Docker, `/app/db` is backed by the named volume `finally-data` (see §11), not by this folder.
- **`planning/`** contains project-wide documentation, including this plan. All agents reference files here as the shared contract.
- **`test/`** contains Playwright E2E tests and supporting infrastructure (e.g., `docker-compose.test.yml`). Unit tests live within `frontend/` and `backend/` respectively, following each framework's conventions.
- **`scripts/`** contains start/stop scripts that wrap Docker commands.

---

## 5. Environment Variables

```bash
# Required: OpenRouter API key for LLM chat functionality
OPENROUTER_API_KEY=your-openrouter-api-key-here

# Optional: Massive (Polygon.io) API key for real market data
# If not set, the built-in market simulator is used (recommended for most users)
MASSIVE_API_KEY=

# Optional: Set to "true" for deterministic mock LLM responses (testing)
LLM_MOCK=false

# Optional: SQLite file location. Default: <repo root>/db/finally.db
# The Dockerfile sets FINALLY_DB_PATH=/app/db/finally.db
FINALLY_DB_PATH=
```

### Behavior

- If `MASSIVE_API_KEY` is set and non-empty → backend uses Massive REST API for market data
- If `MASSIVE_API_KEY` is absent or empty → backend uses the built-in market simulator
- If `LLM_MOCK=true` → backend returns deterministic mock LLM responses (for E2E tests)
- If `OPENROUTER_API_KEY` is missing and `LLM_MOCK` is not `true` → the backend logs a warning at startup and every chat request returns the fallback response (§9); the rest of the app works normally
- The backend reads `.env` from the project root. In Docker it is supplied via `--env-file`; for local `uv run` from `backend/`, the app loads it with `python-dotenv` (`find_dotenv()` or an explicit path to the repo root's `.env`)

---

## 6. Market Data

### Two Implementations, One Interface

Both the simulator and the Massive client implement the same abstract interface. The backend selects which to use based on the environment variable. All downstream code (SSE streaming, price cache, frontend) is agnostic to the source.

### Simulator (Default)

- Generates prices using geometric Brownian motion (GBM) with configurable drift and volatility per ticker
- Updates at ~500ms intervals
- Correlated moves across tickers (e.g., tech stocks move together)
- Occasional random "events" — sudden 2-5% moves on a ticker for drama
- Starts from realistic seed prices (e.g., AAPL ~$190, GOOGL ~$175, etc.)
- Runs as an in-process background task — no external dependencies
- Unknown tickers are accepted: any symbol that passes ticker validation (below) gets a random seed price ($50–$300) and default GBM parameters, and is priced in the cache immediately on add (seeding is already implemented; validation is not — see below)
- Seed prices for non-default tickers are random, so tests must not assert specific prices for them

### Ticker Validation (one rule, enforced in the API layer)

The API layer (watchlist and trade endpoints, including LLM-driven actions) validates every ticker **before** calling the market layer; the market layer itself does not validate:
1. Strip and uppercase the input, then require `^[A-Z.]{1,10}$` (class shares use a dot, e.g. `BRK.B`, which is the form Massive uses). Failure → 400 `"Invalid ticker"`
2. Simulator mode: any ticker that passes step 1 is valid
3. Massive mode: on add, `MassiveDataSource.add_ticker` makes one single-ticker snapshot call. No data returned → 400 `"Unknown ticker"`. Data returned → the price is written to the cache immediately, so the new ticker is tradeable at once (no wait for the next poll). This costs one API call per new ticker, which is acceptable on the free tier for manual use

### Massive API (Optional)

- REST API polling (not WebSocket) — simpler, works on all tiers
- Polls for the union of all tracked tickers (watchlist ∪ held positions) on a configurable interval
- Adding a ticker is validated with a single-ticker snapshot call (see Ticker Validation)
- The frontend needs no Massive-specific behaviour — a slower poll cadence simply means slower ticks
- Free tier (5 calls/min): poll every 15 seconds
- Paid tiers: poll every 2-15 seconds depending on tier
- Parses REST response into the same format as the simulator
- On 429, back off exponentially (doubling, capped at 2 minutes) and reset after a successful poll; on 401, log once and keep retrying at the normal interval. Tickers missing from a poll response are logged at debug level and keep their last cached price
- Exposes the time of the last successful poll, which `/api/health` reports

### Tracked Tickers (ownership)

The tracked set is watchlist ∪ held positions, and the backend's watchlist/portfolio layer owns it — not the market layer:
- At startup (lifespan), register every ticker in the watchlist ∪ positions with the market source
- Call the market source's `add_ticker` when a ticker enters the set (watchlist add or first buy)
- Call `remove_ticker` only when a ticker leaves **both** the watchlist and the positions table (removing a held ticker from the watchlist, or fully selling a ticker that is not on the watchlist, triggers no removal until the other condition is also met)

### Shared Price Cache

- A single background task (simulator or Massive poller) writes to an in-memory price cache
- The cache holds the latest price, previous price, and timestamp for each ticker
- Prices are stored rounded to 4 decimal places (not 2), so sub-dollar tickers keep their precision. `change` and `change_percent` are computed from the stored values
- SSE streams read from this cache and push updates to connected clients
- This architecture supports future multi-user scenarios without changes to the data layer

### SSE Streaming

- Endpoint: `GET /api/stream/prices`
- Long-lived SSE connection; client uses native `EventSource` API
- Server checks the cache every ~500ms and, on every cache version change, pushes the latest prices for **all** tracked tickers (watchlist ∪ held positions)
- Tracked tickers are the watchlist plus any held positions: removing a ticker from the watchlist while still holding it keeps it priced (it just disappears from the watchlist panel)
- Each SSE message is a single `data:` line containing a JSON map keyed by ticker (this is what `backend/app/market/stream.py` already sends):
  ```json
  {"AAPL": {"ticker": "AAPL", "price": 190.12, "previous_price": 190.05, "timestamp": 1764230400.5,
            "change": 0.07, "change_percent": 0.037, "direction": "up"}, "...": {}}
  ```
  `change` / `change_percent` are relative to the previous tick, not the day
- The server sends `retry: 1000`; the client relies on `EventSource`'s built-in reconnection

### Required Fixes to the Existing Market Package

The review in `planning/REVIEW.md` (C1–C8) found these issues in `backend/app/market/`. Fix them before building on the package:
- `create_stream_router` must create a new `APIRouter` inside the factory, not add routes to a module-level router (`stream.py`)
- `PriceCache.update` rounds to 4 decimals, not 2 (`cache.py`), and uses `timestamp if timestamp is not None else time.time()`
- `MassiveDataSource.add_ticker` validates the ticker and puts its price in the cache immediately (see Ticker Validation); add the 429 backoff
- `_generate_events` re-raises `CancelledError` after logging
- `SimulatorDataSource.start()` raises if called twice; `add_ticker` before `start()` logs a warning

---

## 7. Database

### SQLite with Automatic Initialization

The backend checks for the SQLite database once at startup, in the FastAPI lifespan hook (one code path, no race between first requests). If the file doesn't exist or tables are missing, it creates the schema and seeds default data. This means:

- No separate migration step
- No manual database setup
- Fresh Docker volumes start with a clean, seeded database automatically

### Schema

All tables except `users_profile` include a `user_id` column defaulting to `"default"`; in `users_profile`, the `id` column *is* the user id. This is hardcoded for now (single-user) but enables future multi-user support without schema migration.

**users_profile** — User state (cash balance)
- `id` TEXT PRIMARY KEY (default: `"default"`)
- `cash_balance` REAL (default: `10000.0`)
- `created_at` TEXT (ISO timestamp)

**watchlist** — Tickers the user is watching
- `id` TEXT PRIMARY KEY (UUID)
- `user_id` TEXT (default: `"default"`)
- `ticker` TEXT
- `added_at` TEXT (ISO timestamp)
- UNIQUE constraint on `(user_id, ticker)`

**positions** — Current holdings (one row per ticker per user)
- `id` TEXT PRIMARY KEY (UUID)
- `user_id` TEXT (default: `"default"`)
- `ticker` TEXT
- `quantity` REAL (fractional shares supported)
- `avg_cost` REAL
- `updated_at` TEXT (ISO timestamp)
- UNIQUE constraint on `(user_id, ticker)`

**trades** — Trade history (append-only log)
- `id` TEXT PRIMARY KEY (UUID)
- `user_id` TEXT (default: `"default"`)
- `ticker` TEXT
- `side` TEXT (`"buy"` or `"sell"`)
- `quantity` REAL (fractional shares supported)
- `price` REAL
- `executed_at` TEXT (ISO timestamp)

**portfolio_snapshots** — Portfolio value over time (for P&L chart). Recorded once at startup (after seeding, so a fresh install has a data point immediately), every 30 seconds by a background task, and immediately after each trade execution. A held ticker with no cached price is valued at `avg_cost` for the snapshot.
- `id` TEXT PRIMARY KEY (UUID)
- `user_id` TEXT (default: `"default"`)
- `total_value` REAL
- `recorded_at` TEXT (ISO timestamp)

**chat_messages** — Conversation history with LLM
- `id` TEXT PRIMARY KEY (UUID)
- `user_id` TEXT (default: `"default"`)
- `role` TEXT (`"user"` or `"assistant"`)
- `content` TEXT
- `actions` TEXT (JSON — trades and watchlist changes attempted, with outcome; null for user messages). Shape:
  ```json
  {"trades": [{"ticker": "AAPL", "side": "buy", "quantity": 10, "price": 190.12, "status": "executed"},
              {"ticker": "TSLA", "side": "buy", "quantity": 50, "status": "failed", "error": "Insufficient cash"}],
   "watchlist_changes": [{"ticker": "PYPL", "action": "add", "status": "executed"}]}
  ```
- `created_at` TEXT (ISO timestamp)

### Default Seed Data

- One user profile: `id="default"`, `cash_balance=10000.0`
- Ten watchlist entries: AAPL, GOOGL, MSFT, AMZN, TSLA, NVDA, META, JPM, V, NFLX

---

## 8. API Endpoints

### Market Data
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/stream/prices` | SSE stream of live price updates |

### Portfolio
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/portfolio` | Current positions, cash balance, total value, unrealized P&L |
| POST | `/api/portfolio/trade` | Execute a trade: `{ticker, quantity, side}` |
| GET | `/api/portfolio/history` | Portfolio value snapshots over time (for P&L chart) |

### Watchlist
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/watchlist` | Current watchlist tickers with latest prices |
| POST | `/api/watchlist` | Add a ticker: `{ticker}` |
| DELETE | `/api/watchlist/{ticker}` | Remove a ticker |

### Chat
| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/chat` | Send a message, receive complete JSON response (message + executed actions) |

### System
| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/health` | Health check (for Docker/deployment) |

### Response Shapes

`GET /api/portfolio`:
```json
{
  "cash_balance": 8098.80,
  "total_value": 10002.40,
  "total_unrealized_pnl": 2.40,
  "positions": [
    {"ticker": "AAPL", "quantity": 10, "avg_cost": 190.12, "current_price": 190.36,
     "market_value": 1903.60, "unrealized_pnl": 2.40, "pnl_percent": 0.13}
  ]
}
```

`GET /api/portfolio/history` returns snapshots from the last 24 hours, oldest first, downsampled to at most ~500 points (if there are more than 500 rows, keep every ⌈n/500⌉th row and always include the most recent):
```json
[{"total_value": 10000.0, "recorded_at": "2026-11-27T10:00:00Z"}]
```

`POST /api/portfolio/trade` returns the executed trade: `{"ticker", "side", "quantity", "price", "executed_at"}`. The frontend refetches `/api/portfolio` afterwards.

`GET /api/watchlist` returns entries in the order they were added. `price` and `change_percent` are `null` if no price is cached yet; `change_percent` is relative to the previous tick (sparklines and since-page-load change are computed on the frontend):
```json
[{"ticker": "AAPL", "price": 190.12, "change_percent": 0.037, "added_at": "2026-11-27T10:00:00Z"}]
```

`POST /api/watchlist` returns 201 with the new entry (same shape as above). Adding a ticker that is already on the watchlist is idempotent: 200 with the existing entry.

`DELETE /api/watchlist/{ticker}` returns 204. Removing a ticker that is still held is allowed: it leaves the watchlist panel but stays priced (see Tracked Tickers in §6).

`GET /api/health` returns `{"status": "ok", "market_source": "simulator" | "massive", "last_price_update": 1764230400.5}`. `last_price_update` is the most recent cache timestamp, or `null`.

`POST /api/chat` returns `{"message": "...", "actions": {...}}`, with `actions` in the same shape stored in `chat_messages`. It always returns 200 (see §9).

### Errors

Use FastAPI's default `{"detail": ...}` body:
- **422** — malformed request bodies (missing fields, wrong types, bad `side` value). This is FastAPI/Pydantic's default and is left as-is
- **400** — business-rule failures checked by our code: insufficient cash, insufficient shares, invalid ticker, unknown ticker (Massive), quantity ≤ 0, no price available yet
- **404** — removing a ticker that isn't on the watchlist

Inside chat, none of these become HTTP errors: each failed action is recorded with `status: "failed"` and the same error text as `detail`.

### Trade Execution Rules

- The ticker is validated first (§6 Ticker Validation). If it is valid but untracked, it is added to the watchlist, and **it stays on the watchlist even if the trade then fails**. If there's still no cached price, the trade is rejected with "no price yet, retry"
- Fills at the current price from the price cache
- `quantity` must be > 0; fractional quantities are allowed
- Trade cash amount = `round(quantity × fill_price, 2)`. A buy requires this amount ≤ `cash_balance`; buys subtract it and sells add it. `cash_balance` is always stored rounded to cents
- Buys update `avg_cost` as a quantity-weighted average, stored unrounded; sells leave `avg_cost` unchanged
- When a position's quantity drops to ≤ 1e-9 the row is deleted (avoids float dust when selling everything). A fully sold ticker stays on the watchlist if it is on it
- Each trade (cash update, position update, trade-log insert, portfolio snapshot) runs in a single SQLite transaction
- **All trade execution is serialized** by one process-wide `asyncio.Lock`, held from the cash/shares check through the commit, so concurrent requests (trade bar and chat at the same time) cannot double-spend. The app runs as a single uvicorn worker, so an in-process lock is enough
- Manual trades and LLM trades share this exact code path

---

## 9. LLM Integration

When writing code to make calls to LLMs, use cerebras-inference skill to use LiteLLM via OpenRouter to the `openrouter/openai/gpt-oss-120b` model with Cerebras as the inference provider. Structured Outputs should be used to interpret the results.

The skill (`.claude/skills/cerebras/SKILL.md`) is the single source of truth for the call. It pins the provider with `extra_body={"provider": {"order": ["cerebras"]}}`. OpenRouter fallbacks stay enabled (the default), so chat keeps working if Cerebras is unavailable, only slower.

There is an OPENROUTER_API_KEY in the .env file in the project root.

### How It Works

When the user sends a chat message, the backend:

1. Loads the user's current portfolio context (cash, positions with P&L, watchlist with live prices, total portfolio value)
2. Loads recent conversation history from the `chat_messages` table (the last 20 messages)
3. Constructs a prompt with a system message, portfolio context, conversation history, and the user's new message
4. Calls the LLM via LiteLLM → OpenRouter, requesting structured output, using the cerebras-inference skill
5. Parses and validates the complete structured JSON response with Pydantic
6. Auto-executes the actions in a fixed order: all `watchlist_changes` first, then all `trades`, each list in the order given. Each trade is validated against the cash and positions left by the previous one, and a failed action does not stop the rest. Each outcome is recorded (executed, or failed with error)
7. Stores the user message and the assistant message with its actions (with outcomes) in `chat_messages`. The user message is stored even when the LLM call fails, and the fallback reply is stored as the assistant message
8. Returns the complete JSON response to the frontend (no token-by-token streaming — Cerebras inference is fast enough that a loading indicator is sufficient)

### Structured Output Schema

The LLM is instructed to respond with JSON matching this schema:

```json
{
  "message": "Your conversational response to the user",
  "trades": [
    {"ticker": "AAPL", "side": "buy", "quantity": 10}
  ],
  "watchlist_changes": [
    {"ticker": "PYPL", "action": "add"}
  ]
}
```

- `message` (required): The conversational text shown to the user
- `trades` (optional): Array of trades to auto-execute. Each trade goes through the same validation as manual trades (sufficient cash for buys, sufficient shares for sells)
- `watchlist_changes` (optional): Array of watchlist modifications

### Auto-Execution

Trades specified by the LLM execute automatically — no confirmation dialog. This is a deliberate design choice:
- It's a simulated environment with fake money, so the stakes are zero
- It creates an impressive, fluid demo experience
- It demonstrates agentic AI capabilities — the core theme of the course

There is **one LLM call per chat message, plus at most one retry if the output fails validation** (see Malformed Responses). If a trade fails validation (e.g., insufficient cash), the backend records it in `actions` with `status: "failed"` and its `error`, and the frontend shows it inline (e.g. "✗ Buy 50 TSLA — insufficient cash"). There's no second LLM call to explain failures — faster, cheaper, and deterministic.

### Malformed Responses and Other Failures

If the LLM output fails Pydantic validation, retry the call once. If it fails again, return `{"message": "Sorry, I couldn't process that.", "actions": {"trades": [], "watchlist_changes": []}}` with HTTP 200, so the chat UI never breaks.

Every other LLM failure returns the same fallback body with HTTP 200, **without** a retry: a timeout (30s per call), an OpenRouter 429 or 5xx, a network error, or a missing or invalid `OPENROUTER_API_KEY`. The error is logged on the server. The user message and the fallback reply are stored as normal (step 7).

### System Prompt Guidance

The LLM should be prompted as "FinAlly, an AI trading assistant" with instructions to:
- Analyze portfolio composition, risk concentration, and P&L
- Suggest trades with reasoning
- Execute trades when the user asks or agrees
- Manage the watchlist proactively
- Be concise and data-driven in responses
- Always respond with valid structured JSON

### LLM Mock Mode

When `LLM_MOCK=true`, the backend returns deterministic mock responses instead of calling OpenRouter. This enables:
- Fast, free, reproducible E2E tests
- Development without an API key
- CI/CD pipelines

Mock rules (case-insensitive keyword matching on the user message; E2E tests rely on these exactly):
- `buy <N> <TICKER>` → message "Buying N TICKER." plus that buy trade
- `sell <N> <TICKER>` → message "Selling N TICKER." plus that sell trade
- `add <TICKER>` → message "Adding TICKER to your watchlist." plus a watchlist add
- `remove <TICKER>` → message "Removing TICKER from your watchlist." plus a watchlist remove
- anything else → the fixed message "This is a mock response from FinAlly." with no actions

Matching details:
- Rules are tried in the order listed and the **first match wins**, so a mock response has at most one action ("buy 5 AAPL and add PYPL" only buys)
- `N` may be fractional (`\d+(\.\d+)?`); `TICKER` is the next word, uppercased in the message and the action. It then goes through normal ticker validation
- A `remove` for a ticker that isn't on the watchlist is recorded as a failed action with error "Not on watchlist". Chat never returns 404, and this applies to real LLM responses too

Mock responses go through the same execution, storage and response path as real ones.

---

## 10. Frontend Design

### Layout

The frontend is a single-page application with a dense, terminal-inspired layout. The specific component architecture and layout system is up to the Frontend Engineer, but the UI should include these elements:

- **Watchlist panel** — grid/table of watched tickers with: ticker symbol, current price (flashing green/red on change), change % since page load (measured from the first price the frontend receives for that ticker, since the simulator has no previous close), and a sparkline mini-chart (accumulated from SSE since page load)
- **Main chart area** — larger chart for the currently selected ticker, with at minimum price over time. Clicking a ticker in the watchlist selects it here. Shows prices since page load, from the same frontend buffer as the sparklines (no backend price history). Cap the buffer at the last 1,000 points per ticker.
- **Portfolio heatmap** — treemap visualization where each rectangle is a position, sized by portfolio weight, colored by unrealized P&L % versus average cost (the same value as `pnl_percent`, recomputed live from SSE prices; green = profit, red = loss) on a scale clamped at ±10%. Cash is not shown as a tile. With no positions, show an empty-state message.
- **P&L chart** — line chart showing total portfolio value over time, using data from `portfolio_snapshots`
- **Positions table** — tabular view of all positions: ticker, quantity, avg cost, current price, unrealized P&L, P&L % (`pnl_percent`: versus average cost, not since page load like the watchlist column)
- **Trade bar** — simple input area: ticker field, quantity field, buy button, sell button. Market orders, instant fill.
- **AI chat panel** — docked/collapsible sidebar. Message input, scrolling conversation history, loading indicator while waiting for LLM response. Trade executions and watchlist changes shown inline as confirmations.
- **Header** — portfolio total value (updating live), connection status indicator, cash balance

### Technical Notes

- Use `EventSource` for SSE connection to `/api/stream/prices`
- Charting: Lightweight Charts (canvas) for the main price chart and the P&L chart. Draw sparklines as plain SVG polylines (no library). Build the heatmap as a small custom treemap (CSS grid or a squarified layout), or use Recharts `<Treemap>` for that one component only
- Live values: fetch `/api/portfolio` on load and after each trade or chat action, then recompute market value, P&L and the header total on the frontend from SSE prices. No polling
- Price flash effect: on receiving a new price, briefly apply a CSS class with background color transition, then remove it
- All API calls go to the same origin (`/api/*`) — no CORS configuration needed
- Tailwind CSS for styling with a custom dark theme

---

## 11. Docker & Deployment

### Multi-Stage Dockerfile

```
Stage 1: Node 20 slim
  - Copy frontend/
  - npm install && npm run build (produces static export)

Stage 2: Python 3.12 slim
  - Install uv
  - Copy backend/ to /app
  - uv sync --frozen --no-dev (install Python dependencies from lockfile)
  - Copy frontend build output (frontend/out) to /app/static
  - ENV FINALLY_DB_PATH=/app/db/finally.db
  - Expose port 8000
  - CMD: uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 (single worker)
```

FastAPI serves all API routes first, then mounts `/app/static` at `/` with `StaticFiles(html=True)` on port 8000. The static directory is configurable so local runs can point at `frontend/out`.

### Docker Volume

The SQLite database persists via a named Docker volume:

```bash
docker run -v finally-data:/app/db -p 8000:8000 --env-file .env finally
```

The named volume `finally-data` is mounted at `/app/db` in the container, and the backend writes `finally.db` there. The project's own `db/` folder is not used in Docker; it only holds the database for local non-Docker runs.

### Start/Stop Scripts

**`scripts/start_mac.sh`** (macOS/Linux):
- Builds the Docker image if not already built (or if `--build` flag passed)
- Runs the container with the volume mount, port mapping, and `.env` file
- Prints the URL to access the app (no automatic browser opening)

**`scripts/stop_mac.sh`** (macOS/Linux):
- Stops and removes the running container
- Does NOT remove the volume (data persists)

**`scripts/start_windows.ps1`** / **`scripts/stop_windows.ps1`**: PowerShell equivalents for Windows.

All scripts should be idempotent — safe to run multiple times.

### Optional Cloud Deployment

The container is designed to deploy to AWS App Runner, Render, or any container platform. A Terraform configuration for App Runner may be provided in a `deploy/` directory as a stretch goal, but is not part of the core build.

---

## 12. Testing Strategy

### Unit Tests (within `frontend/` and `backend/`)

**Backend (pytest)**:
- Market data: simulator generates valid prices, GBM math is correct, Massive API response parsing works, both implementations conform to the abstract interface
- Portfolio: trade execution logic, P&L calculations, edge cases (selling more than owned, buying with insufficient cash, selling at a loss)
- LLM: structured output parsing handles all valid schemas, graceful handling of malformed responses, trade validation within chat flow
- API routes: correct status codes, response shapes, error handling

**Frontend (Vitest + React Testing Library; ESLint and Prettier for lint/format, matching the backend's `ruff`)**:
- Component rendering with mock data
- Price flash animation triggers correctly on price changes
- Watchlist CRUD operations
- Portfolio display calculations
- Chat message rendering and loading state

### E2E Tests (in `test/`)

**Infrastructure**: A separate `docker-compose.test.yml` in `test/` that spins up the app container plus a Playwright container. This keeps browser dependencies out of the production image.

**Environment**: Tests run with `LLM_MOCK=true` by default for speed and determinism. Prices are random, so tests never assert specific prices. They assert relationships instead, e.g. cash decreased by `round(quantity × price, 2)` using the `price` returned by the trade response.

**Key Scenarios**:
- Fresh start: default watchlist appears, $10k balance shown, prices are streaming
- Add and remove a ticker from the watchlist
- Buy shares: cash decreases, position appears, portfolio updates
- Sell shares: cash increases, position updates or disappears
- Portfolio visualization: heatmap renders with correct colors, P&L chart has data points
- AI chat (mocked): send a message, receive a response, trade execution appears inline
- SSE resilience: disconnect and verify reconnection

