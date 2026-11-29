"""MassiveDataSource: plan-mode detection, error handling, add/remove behaviour.

Uses FakeMassiveClient, which returns real SDK model objects (REVIEW M4).
"""

import asyncio
import time
from datetime import date

import pytest
from massive.exceptions import BadResponse
from massive.rest.models import TickerSnapshot

from app.market import PriceCache, UnknownTickerError
from app.market.massive_client import (
    MAX_BACKOFF,
    MassiveDataSource,
    classify_error,
    pick_price,
    recent_weekdays,
)

from ..helpers import eventually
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


# ---- additional coverage --------------------------------------------------------


def test_classify_other_and_rate_limit_variants():
    assert classify_error(BadResponse('{"status":"ERROR","error":"internal"}')) == "other"
    assert classify_error(BadResponse("Too Many Requests")) == "rate_limited"
    assert classify_error(BadResponse("rate limit hit")) == "rate_limited"


def test_pick_price_fallback_chain():
    def snap(d):
        return TickerSnapshot.from_dict({"ticker": "AAPL", **d})

    full = snapshot_json("AAPL", last=3.0, minute=2.0, prev=1.0)
    assert pick_price(snap({**full, "fmv": 4.0})) == 4.0
    assert pick_price(snap(full)) == 3.0
    assert pick_price(snap(snapshot_json("AAPL", minute=2.0, prev=1.0))) == 2.0
    assert (
        pick_price(snap({"day": {"o": 5, "h": 5, "l": 5, "c": 5.5, "v": 1}, "prevDay": {"c": 1.0}}))
        == 5.5
    )
    assert pick_price(snap(snapshot_json("AAPL", prev=1.0))) == 1.0
    assert pick_price(snap({})) is None
    # zero-valued fields (empty pre-market bars) fall through
    assert pick_price(snap({"min": {"c": 0}, "day": {"c": 0}, "prevDay": {"c": 7.0}})) == 7.0


def test_name_and_real_client_has_no_sdk_retries():
    src = MassiveDataSource("dummy-key", PriceCache())
    assert src.name == "massive"
    assert src._client.retries == 0


async def test_last_trade_price_used_with_poll_timestamp():
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=190.5, minute=190.0)})
    src, cache = make(fake)
    before = time.time()
    await src.start(["AAPL"])
    u = cache.get("AAPL")
    assert u.price == 190.5
    assert u.timestamp >= before  # receive time, not the exchange's ns timestamp
    assert src.mode == "snapshot"
    await src.stop()


async def test_one_call_per_poll_for_all_tickers():
    tickers = ["AAPL", "MSFT", "JPM"]
    fake = FakeMassiveClient({t: snapshot_json(t, last=1.0) for t in tickers})
    src, _ = make(fake)
    await src.start(tickers)
    assert fake.calls == [("snapshot_all", tuple(tickers))]
    await src.stop()


async def test_add_ticker_snapshot_prices_immediately():
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "PYPL": snapshot_json("PYPL", minute=70.25)}
    )
    src, cache = make(fake)
    await src.start(["AAPL"])
    await src.add_ticker("PYPL")
    assert cache.get_price("PYPL") == 70.25
    assert fake.calls[-1] == ("snapshot_ticker", "PYPL")
    await src.add_ticker("PYPL")  # no-op: no extra call
    assert fake.calls[-1] == ("snapshot_ticker", "PYPL") and len(fake.calls) == 2
    await src.stop()


async def test_add_ticker_empty_snapshot_is_unknown():
    """A snapshot with no price fields, or the SDK's [] for a body without 'ticker'."""
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "EMPTY": {"ticker": "EMPTY"}}
    )
    src, _ = make(fake)
    await src.start(["AAPL"])
    with pytest.raises(UnknownTickerError):
        await src.add_ticker("EMPTY")
    fake.get_snapshot_ticker = lambda market_type, ticker: []
    with pytest.raises(UnknownTickerError):
        await src.add_ticker("WEIRD")
    assert src.get_tickers() == ["AAPL"]
    await src.stop()


async def test_add_ticker_forbidden_switches_to_eod():
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)}, prev={"PYPL": 71.0})
    src, cache = make(fake)
    await src.start(["AAPL"])
    fake.forbidden = True  # e.g. plan downgraded mid-session
    await src.add_ticker("PYPL")
    assert src.mode == "eod"
    assert cache.get_price("PYPL") == 71.0
    await src.stop()


async def test_eod_add_known_ticker_prices_from_prev_close():
    fake = FakeMassiveClient(forbidden=True, prev={"PYPL": 72.5})
    src, cache = make(fake)
    await src.start([])
    await src.add_ticker("PYPL")
    assert cache.get_price("PYPL") == 72.5
    await src.stop()


async def test_eod_walks_back_over_empty_days(monkeypatch):
    days = [date(2026, 11, 27), date(2026, 11, 26)]
    monkeypatch.setattr(
        "app.market.massive_client.recent_weekdays", lambda start, stop_after, limit=4: days
    )
    fake = FakeMassiveClient(forbidden=True, grouped={"2026-11-26": [{"T": "AAPL", "c": 189.0}]})
    src, cache = make(fake)
    await src.start(["AAPL"])
    assert cache.get_price("AAPL") == 189.0
    assert ("grouped", "2026-11-27") in fake.calls and ("grouped", "2026-11-26") in fake.calls
    assert src._eod_date == date(2026, 11, 26)
    await src.stop()


async def test_eod_refreshes_after_interval(monkeypatch):
    monkeypatch.setattr(
        "app.market.massive_client.recent_weekdays",
        lambda start, stop_after, limit=4: [date(2026, 11, 27)],
    )
    fake = FakeMassiveClient(forbidden=True, grouped={"2026-11-27": [{"T": "AAPL", "c": 189.0}]})
    src, cache = make(fake, eod_refresh=0.0)
    await src.start(["AAPL"])
    fake.grouped["2026-11-27"] = [{"T": "AAPL", "c": 190.0}]
    await src._poll_once()
    assert cache.get_price("AAPL") == 190.0
    await src.stop()


async def test_other_error_keeps_delay_and_logs(caplog):
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)})
    src, cache = make(fake, poll_interval=15)
    await src.start(["AAPL"])
    v = cache.version
    fake.raise_next = '{"status":"ERROR","error":"internal server error"}'
    await src._poll_once()
    assert src._delay == 15 and cache.version == v
    assert "Massive poll failed" in caplog.text
    await src.stop()


async def test_unexpected_exception_does_not_raise(caplog):
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)})

    def boom(market_type, tickers):
        raise ConnectionError("network down")

    fake.get_snapshot_all = boom
    src, cache = make(fake)
    await src.start(["AAPL"])  # start never raises because of the network
    assert cache.get("AAPL") is None
    assert "Massive poll failed" in caplog.text
    await src.stop()


async def test_ticker_removed_during_inflight_poll_is_dropped():
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "MSFT": snapshot_json("MSFT", last=2.0)}
    )
    src, cache = make(fake)
    await src.start(["AAPL", "MSFT"])
    real = fake.get_snapshot_all

    def remove_mid_fetch(market_type, tickers):
        src._tickers = [t for t in src._tickers if t != "MSFT"]  # as remove_ticker would
        return real(market_type, tickers)

    fake.get_snapshot_all = remove_mid_fetch
    cache.remove("MSFT")
    await src._poll_once()
    assert "MSFT" not in cache and cache.get_price("AAPL") == 1.0
    await src.stop()


async def test_concurrent_adds_append_once():
    fake = FakeMassiveClient(
        {"AAPL": snapshot_json("AAPL", last=1.0), "PYPL": snapshot_json("PYPL", last=70.0)}
    )
    src, _ = make(fake)
    await src.start(["AAPL"])
    await asyncio.gather(src.add_ticker("PYPL"), src.add_ticker("PYPL"))
    assert src.get_tickers() == ["AAPL", "PYPL"]
    await src.stop()


async def test_empty_ticker_set_makes_no_calls():
    fake = FakeMassiveClient()
    src, _ = make(fake)
    await src.start([])
    await src._poll_once()
    assert fake.calls == []
    await src.stop()


async def test_remove_ticker_clears_eod_close():
    fake = FakeMassiveClient(forbidden=True, prev={"AAPL": 1.0, "PYPL": 2.0})
    src, cache = make(fake)
    await src.start(["AAPL"])
    await src.add_ticker("PYPL")
    await src.remove_ticker("PYPL")
    assert "PYPL" not in src._eod_closes and "PYPL" not in cache
    assert src.get_tickers() == ["AAPL"]
    await src.stop()


async def test_poll_loop_uses_backoff_delay():
    fake = FakeMassiveClient({"AAPL": snapshot_json("AAPL", last=1.0)})
    src, cache = make(fake, poll_interval=0.01)
    await src.start(["AAPL"])
    await eventually(lambda: len(fake.calls) > 2)  # background loop is polling
    await src.stop()
