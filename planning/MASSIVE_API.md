# Massive API Reference (formerly Polygon.io)

Research for FinAlly's real-market-data mode: how to get **real-time / delayed** and **end-of-day** prices for **several tickers at once** from Massive.

Sources (checked 2026-11-28):
- Official endpoint pages under `https://massive.com/docs/rest/stocks/...` (index: `https://massive.com/docs/rest/llms.txt`). Plan access tables are copied from those pages.
- The installed Python SDK, `massive` **2.2.0** (`backend/.venv/lib/python3.12/site-packages/massive`). Method signatures and model field names below come from its source, not from memory.

Plan prices and rate limits change. The plan tables here describe structure; re-check an endpoint's **Plan Access** section on its docs page before relying on a tier.

---

## 1. Essentials

| Item | Value |
|---|---|
| Base URL | `https://api.massive.com` (never `api.polygon.io`) |
| Auth | Header `Authorization: Bearer <MASSIVE_API_KEY>`. The SDK sets this for you |
| Python package | `massive` (`from massive import RESTClient`). Not `polygon-api-client` |
| Response envelope | JSON with `status` (`OK`, `DELAYED`, `ERROR`, `NOT_AUTHORIZED`), `request_id`, and a payload key (`results`, `tickers` or `ticker`, depending on the endpoint) |
| Free tier rate limit | About 5 requests per minute |

`status: "OK"` does **not** mean real-time. Freshness depends on the plan (see §2).

### Client setup

```python
from massive import RESTClient

# Reads MASSIVE_API_KEY from the environment if api_key is omitted.
client = RESTClient(
    api_key=api_key,
    retries=0,           # see §6: the SDK's own 429 retries burn the free-tier budget
    connect_timeout=10.0,
    read_timeout=10.0,
)
```

The `RESTClient` is **synchronous** (urllib3). In FastAPI, call it with `await asyncio.to_thread(...)` so the event loop is not blocked.

---

## 2. Which endpoint works on which plan

This is the most important finding. **The free (Basic) plan cannot call any snapshot endpoint.** Snapshots return 403 `NOT_AUTHORIZED` on Basic. Basic only gets end-of-day aggregates.

| Endpoint | Basic (free) | Starter | Developer | Advanced | Business |
|---|---|---|---|---|---|
| Full market snapshot `GET /v2/snapshot/locale/us/markets/stocks/tickers` | ✗ | 15-min delayed | 15-min delayed | real-time | real-time |
| Single ticker snapshot `GET /v2/snapshot/locale/us/markets/stocks/tickers/{ticker}` | ✗ | 15-min delayed | 15-min delayed | real-time | real-time |
| Unified snapshot `GET /v3/snapshot` | ✗ | ✓ | ✓ | ✓ | ✓ |
| Last trade `GET /v2/last/trade/{ticker}` | ✗ | ✗ | ✓ | ✓ | ✓ |
| Daily market summary `GET /v2/aggs/grouped/locale/us/market/stocks/{date}` | end-of-day | 15-min delayed | 15-min delayed | real-time | real-time |
| Previous day bar `GET /v2/aggs/ticker/{ticker}/prev` | end-of-day | ✓ | ✓ | ✓ | ✓ |
| Custom bars `GET /v2/aggs/ticker/{ticker}/range/{mult}/{timespan}/{from}/{to}` | end-of-day | ✓ | ✓ | ✓ | ✓ |
| Daily open/close `GET /v1/open-close/{ticker}/{date}` | end-of-day | ✓ | ✓ | ✓ | ✓ |

What each snapshot contains also depends on the plan:
- `lastTrade` is returned only if the plan includes trades (Developer and above). **Starter snapshots have no `lastTrade`.**
- `lastQuote` is returned only if the plan includes quotes (Advanced and above).
- `fmv` (fair market value) is returned only on Business.
- `min` (latest minute bar), `day` (today's bar) and `prevDay` are returned on every plan that has snapshots.

The plan a key holds **cannot be queried from the API**. FinAlly discovers it at runtime: try a snapshot, and fall back to end-of-day aggregates on 403 (see §7).

> **Note for PLAN.md §6.** PLAN.md says "Free tier (5 calls/min): poll every 15 seconds". On the free tier, the only multi-ticker price source is the end-of-day grouped bar. Polling every 15 seconds works, but the prices will not change during the day. Live (delayed) prices need Starter or above.

---

## 3. Real-time / delayed prices for many tickers (paid plans)

### 3.1 Full market snapshot, filtered to our tickers (primary endpoint)

One call returns snapshots for every ticker in the `tickers` list. This is the call FinAlly makes on every poll.

```
GET /v2/snapshot/locale/us/markets/stocks/tickers?tickers=AAPL,MSFT,TSLA
```

Query parameters:

| Param | Notes |
|---|---|
| `tickers` | Comma-separated, **case-sensitive**. If you leave it empty, the response covers the whole market (10,000+ tickers). Always send it |
| `include_otc` | Default `false` |

Response (trimmed from the docs sample):

```json
{
  "status": "OK",
  "count": 1,
  "tickers": [
    {
      "ticker": "AAPL",
      "day":     {"o": 119.62, "h": 120.53, "l": 118.81, "c": 120.4229, "v": 28727868, "vw": 119.725},
      "min":     {"o": 120.435, "h": 120.468, "l": 120.37, "c": 120.4201, "v": 270796, "t": 1684428720000},
      "prevDay": {"o": 117.19, "h": 119.63, "l": 116.44, "c": 119.49, "v": 110597265, "vw": 118.4998},
      "lastTrade": {"p": 120.47, "s": 236, "t": 1605195918306274000, "x": 10, "c": [14, 41]},
      "lastQuote": {"p": 120.46, "s": 8, "P": 120.47, "S": 4, "t": 1605195918507251700},
      "todaysChange": 0.98,
      "todaysChangePerc": 0.82,
      "updated": 1605195918306274000
    }
  ]
}
```

Tickers that are unknown or have no data are left out of `tickers[]`. No error is returned for them.

Snapshot data is cleared daily at 3:30 AM ET and refills from about 4:00 AM ET as exchanges report. Before the first trade of the day, `day` and `min` can be empty while `prevDay` is still set.

**SDK call:**

```python
from massive.rest.models import SnapshotMarketType

snapshots = client.get_snapshot_all(
    market_type=SnapshotMarketType.STOCKS,   # or "stocks"
    tickers=["AAPL", "MSFT", "TSLA"],        # the SDK joins a list with commas
)
for snap in snapshots:                       # list[TickerSnapshot]
    print(snap.ticker, pick_price(snap))
```

**SDK field mapping (`massive.rest.models.TickerSnapshot`)**. These names differ from the JSON keys, which is easy to get wrong:

| JSON | SDK attribute | Type / unit |
|---|---|---|
| `ticker` | `snap.ticker` | str |
| `fmv` | `snap.fair_market_value` | float, Business only |
| `lastTrade.p` | `snap.last_trade.price` | float |
| `lastTrade.t` | `snap.last_trade.sip_timestamp` | int, **nanoseconds** |
| `min.c` | `snap.min.close` | float |
| `min.t` | `snap.min.timestamp` | int, **milliseconds** |
| `day.c` | `snap.day.close` | float |
| `prevDay.c` | `snap.prev_day.close` | float |
| `todaysChangePerc` | `snap.todays_change_percent` | float |
| `updated` | `snap.updated` | int, nanoseconds |

`LastTrade` has **no `timestamp` attribute**. `snap.last_trade.timestamp` raises `AttributeError`. The current `backend/app/market/massive_client.py` makes this mistake, and its tests pass only because they use `MagicMock` objects (see `MARKET_INTERFACE.md` §8). Any of `last_trade`, `min`, `day`, `prev_day` can be `None`.

### 3.2 Choosing "the price" from a snapshot

No single field is "the current price". Take the first value that is present:

1. `fair_market_value`: Business plans only
2. `last_trade.price`: Developer and above
3. `min.close`: the latest minute bar. This is the live price on Starter
4. `day.close`: today's bar so far
5. `prev_day.close`: yesterday's close. This is a fallback before the open, not a live price

```python
def pick_price(snap) -> float | None:
    """Best available price from a TickerSnapshot, across all plan tiers."""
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
```

### 3.3 Single ticker snapshot (validating a new ticker)

```
GET /v2/snapshot/locale/us/markets/stocks/tickers/AAPL
```

Same object as one element of §3.1, under the key `ticker` instead of `tickers[]`. FinAlly uses this on `add_ticker` to check that a ticker exists and to put its price in the cache straight away (PLAN.md §6, Ticker Validation).

```python
snap = client.get_snapshot_ticker(SnapshotMarketType.STOCKS, "AAPL")  # TickerSnapshot
```

An unknown ticker produces a non-200 response, which the SDK raises as `massive.exceptions.BadResponse` with the response body as its message. Some symbols may instead return a snapshot with every price field empty. Treat both cases as "unknown ticker". Confirm the exact body for an unknown symbol with a live key the first time you test it.

### 3.4 Unified snapshot v3 (alternative)

```
GET /v3/snapshot?ticker.any_of=AAPL,MSFT&limit=250
```

Up to 250 tickers per call, paginated via `next_url`. Each result has `last_trade`, `last_minute`, `session` (with `price`, `change_percent`, `previous_close`), `market_status`, and **`last_trade.timeframe`** (`"REAL-TIME"` or `"DELAYED"`). Unknown tickers come back as results with `error` / `message` set, which makes missing tickers visible.

```python
for s in client.list_universal_snapshots(ticker_any_of=["AAPL", "MSFT"], limit=250):
    print(s.ticker, s.session.price if s.session else None)
```

FinAlly does not need this. The v2 endpoint is enough and is what the existing code uses. The v3 endpoint is the right call if you need to tell whether the key is real-time or delayed.

### 3.5 Last trade (single ticker)

```
GET /v2/last/trade/AAPL       ->  client.get_last_trade("AAPL")   # LastTrade
```

One call per ticker, Developer and above. **Do not use it for polling.** Ten tickers would cost ten calls. It is listed for completeness.

---

## 4. End-of-day prices for many tickers (all plans, including free)

### 4.1 Daily market summary / grouped daily (primary EOD endpoint)

One call returns the daily OHLC bar for **every US stock** on a date. Filter the result to our tickers on the client.

```
GET /v2/aggs/grouped/locale/us/market/stocks/2026-11-27?adjusted=true
```

```json
{
  "status": "OK",
  "adjusted": true,
  "queryCount": 11000,
  "resultsCount": 11000,
  "results": [
    {"T": "AAPL", "o": 189.10, "h": 191.20, "l": 188.40, "c": 190.12, "v": 51234567, "vw": 190.01, "n": 612345, "t": 1764277200000}
  ]
}
```

- The response is large (about 11,000 rows). It still counts as one API call.
- On a weekend, a holiday, or a weekday before Basic's EOD data is published (after the close), `results` is missing or empty. The SDK then returns `[]`. Walk back one day at a time until results appear.
- `adjusted=true` (the default) adjusts for splits only, not dividends.

```python
from datetime import date, timedelta

def latest_eod_closes(client, tickers: set[str], max_lookback_days: int = 7) -> tuple[str, dict[str, float]]:
    """Return (trading_date, {ticker: close}) for the most recent date that has data.

    Each date tried costs one API call; on the free tier keep max_lookback_days small.
    """
    day = date.today()
    for _ in range(max_lookback_days):
        bars = client.get_grouped_daily_aggs(day.isoformat(), adjusted=True)  # list[GroupedDailyAgg]
        if bars:
            return day.isoformat(), {b.ticker: b.close for b in bars if b.ticker in tickers and b.close}
        day -= timedelta(days=1)
    return "", {}
```

SDK model `GroupedDailyAgg`: `ticker`, `open`, `high`, `low`, `close`, `volume`, `vwap`, `timestamp` (ms), `transactions`, `otc`.

Once a date with data has been found, cache it. Later polls should ask only for that date and for dates after it, so each poll costs one call.

### 4.2 Previous day bar (single ticker)

```
GET /v2/aggs/ticker/AAPL/prev
```

```json
{"status": "OK", "ticker": "AAPL", "resultsCount": 1,
 "results": [{"T": "AAPL", "o": 115.55, "h": 117.59, "l": 114.13, "c": 115.97, "v": 131704427, "vw": 116.3058, "t": 1605042000000}]}
```

```python
bars = client.get_previous_close_agg("AAPL")   # list[PreviousCloseAgg] (result_key="results"), [] if unknown
close = bars[0].close if bars else None
```

The type hint says `PreviousCloseAgg`, but the SDK returns a **list**, because it deserializes the `results` array. On the free tier, FinAlly uses this to validate a new ticker: an empty list means unknown ticker.

### 4.3 Custom bars (history for one ticker)

```
GET /v2/aggs/ticker/AAPL/range/1/day/2026-10-01/2026-11-27?adjusted=true&sort=asc&limit=5000
```

```python
for bar in client.list_aggs("AAPL", 1, "day", "2026-10-01", "2026-11-27", adjusted=True, sort="asc"):
    print(bar.timestamp, bar.close)          # timestamp = window start, ms
```

`get_aggs(...)` returns a list in one call. `list_aggs(...)` follows `next_url` pages. Timespans are `minute`, `hour`, `day`, `week`, `month`, `quarter`, `year`. `from`/`to` are inclusive. Bars are in Eastern time, and `t` is the **start** of the window in milliseconds.

FinAlly does not need history (charts are built on the frontend from SSE since page load, PLAN.md §10). This endpoint is the one to use if pre-seeding charts is ever added.

### 4.4 Daily open/close (single ticker, single date)

```
GET /v1/open-close/AAPL/2026-11-27   ->  client.get_daily_open_close_agg("AAPL", "2026-11-27")
```

Returns `open`, `high`, `low`, `close`, `pre_market`, `after_hours`, `volume`. This is one call per ticker per date, so it is not suitable for a watchlist.

---

## 5. Timestamps

The units differ by field. Mixing them up is off by 10^6.

| Field | Unit | Convert to Unix seconds |
|---|---|---|
| `lastTrade.t` (v2 stocks snapshot) → `last_trade.sip_timestamp` | ns | `/ 1e9` |
| `lastQuote.t`, `updated`, `fmv_last_updated` | ns | `/ 1e9` |
| `min.t` → `min.timestamp` | ms | `/ 1e3` |
| aggregate `t` (bars, grouped, prev) | ms | `/ 1e3` |

If in doubt, count the digits: 13 means ms, 19 means ns. The existing code divides `lastTrade.t` by 1000, which treats nanoseconds as milliseconds.

---

## 6. Errors, rate limits and retries

How the SDK reports failures (`massive/rest/base.py`, `massive/exceptions.py`):
- A missing key raises `massive.exceptions.AuthError` from the `RESTClient` constructor.
- **Any non-200 response raises `massive.exceptions.BadResponse(body_text)`. The HTTP status code is not kept.** Classify the error by the body text:

| Situation | HTTP | Body contains | FinAlly action |
|---|---|---|---|
| Bad or unknown key | 401 | `"unknown API Key"` / `NOT_AUTHORIZED` | Log once, keep retrying at the normal interval (PLAN.md §6) |
| Plan does not include the endpoint | 403 | `NOT_AUTHORIZED`, `"not entitled"` | Snapshot → switch to EOD mode (§7) |
| Rate limited | 429 | `"maximum requests"`, `"exceeded"`, `"rate limit"`, `"too many requests"` | Exponential backoff (§7) |
| Unknown ticker (single-ticker snapshot) | 404 | `NOT_FOUND` | 400 `"Unknown ticker"` |

```python
from massive.exceptions import BadResponse

def classify(err: BadResponse) -> str:
    text = str(err).lower()
    if any(s in text for s in ("maximum requests", "exceeded", "rate limit", "too many requests")):
        return "rate_limited"
    if "not_authorized" in text or "not entitled" in text or "not authorized" in text:
        return "forbidden"        # plan does not include this endpoint
    if "api key" in text:
        return "unauthorized"
    if "not_found" in text or "not found" in text:
        return "not_found"
    return "other"
```

**SDK retry behaviour.** `RESTClient(retries=3)` is the default. urllib3 retries 413, 429, 499, 500, 502, 503 and 504 itself, with a 0.1 s backoff factor, before raising. On the free tier, one rate-limited poll therefore uses up to 4 of the 5 calls per minute. FinAlly passes `retries=0` and handles backoff in its own poll loop.

---

## 7. How FinAlly uses Massive

Mode is chosen at runtime from what the key is allowed to call:

```
start()
  └─ try get_snapshot_all(tickers)
       ├─ OK          → mode = "snapshot"   poll get_snapshot_all every poll_interval
       └─ 403         → mode = "eod"        poll get_grouped_daily_aggs(latest date) every poll_interval
                                            (Basic plan: prices are yesterday's / today's close)

add_ticker(t)          (one call, price written to the cache immediately)
  ├─ snapshot mode → get_snapshot_ticker(t)      no price → UnknownTickerError
  └─ eod mode      → get_previous_close_agg(t)   [] → UnknownTickerError

poll error handling
  ├─ rate_limited → interval doubles each time, capped at 120 s; reset after one successful poll
  ├─ unauthorized → log once, keep the normal interval
  └─ other        → log, retry at the normal interval
```

Calls per minute at `poll_interval=15 s`: 4 polls plus one call per manual ticker add. That fits the 5/min free limit if tickers are added only occasionally.

The full implementation is in `MARKET_INTERFACE.md` §5.

---

## 8. Quick checks with curl

```bash
# Auth check. Reference data works on every plan.
curl -sS -H "Authorization: Bearer $MASSIVE_API_KEY" \
  "https://api.massive.com/v3/reference/tickers?ticker=AAPL"

# Does this key have snapshots? 200 = Starter or above; 403 = Basic (free)
curl -sS -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $MASSIVE_API_KEY" \
  "https://api.massive.com/v2/snapshot/locale/us/markets/stocks/tickers?tickers=AAPL,MSFT"

# Real-time or delayed? (needs a plan with trades)
curl -sS -H "Authorization: Bearer $MASSIVE_API_KEY" \
  "https://api.massive.com/v3/snapshot?ticker.any_of=AAPL" | jq '.results[0].last_trade.timeframe'

# End-of-day closes for the whole market (works on the free plan)
curl -sS -H "Authorization: Bearer $MASSIVE_API_KEY" \
  "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/2026-11-27" \
  | jq '[.results[] | select(.T == "AAPL" or .T == "MSFT") | {T, c}]'
```

---

## 9. Things not used, and why

- **WebSocket streaming**: real-time streaming needs Advanced. PLAN.md picks REST polling because it works on every tier.
- **Flat Files (S3)**: for bulk history, which FinAlly does not need.
- **`/v2/last/trade` per ticker**: one call per ticker does not fit a 5/min budget.
- **Professional use**: self-serve plans are for non-professional, personal use. A public deployment that shows Massive data to other people may count as redistribution. Check this before deploying FinAlly with a real key.
