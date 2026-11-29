"""API-layer ticker validation and tracked-set ownership (app/tickers.py)."""

import sqlite3

import numpy as np
import pytest

from app.market import PriceCache
from app.market.massive_client import MassiveDataSource
from app.market.simulator import SimulatorDataSource
from app.tickers import (
    TickerError,
    ensure_tracked,
    normalize_ticker,
    release_if_unused,
    tracked_tickers,
)

from .market.fakes import FakeMassiveClient, snapshot_json


@pytest.mark.parametrize(
    "raw,expected",
    [
        (" pypl ", "PYPL"),
        ("aapl", "AAPL"),
        ("brk.b", "BRK.B"),
        ("V", "V"),
        ("ABCDEFGHIJ", "ABCDEFGHIJ"),
    ],
)
def test_normalize_valid(raw, expected):
    assert normalize_ticker(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", "   ", "BRK-B", "AAPL1", "ABCDEFGHIJK", "A B", "$AAPL", None, 5]
)
def test_normalize_invalid(raw):
    with pytest.raises(TickerError, match="^Invalid ticker$"):
        normalize_ticker(raw)


async def test_ensure_tracked_simulator_accepts_anything_valid():
    cache = PriceCache()
    src = SimulatorDataSource(cache, rng=np.random.default_rng(0))
    await src.start([])
    await ensure_tracked(src, "ZZZZQ")
    assert cache.get("ZZZZQ") is not None
    await src.stop()


async def test_ensure_tracked_massive_unknown_ticker():
    cache = PriceCache()
    fake = FakeMassiveClient({"PYPL": snapshot_json("PYPL", last=70.0)})
    src = MassiveDataSource("k", cache, client=fake)
    await src.start([])
    with pytest.raises(TickerError, match="^Unknown ticker$"):
        await ensure_tracked(src, "ZZZZQ")
    await ensure_tracked(src, "PYPL")
    assert cache.get_price("PYPL") == 70.0
    await src.stop()


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(
        """
        CREATE TABLE watchlist (id TEXT PRIMARY KEY, user_id TEXT DEFAULT 'default',
                                ticker TEXT, added_at TEXT, UNIQUE (user_id, ticker));
        CREATE TABLE positions (id TEXT PRIMARY KEY, user_id TEXT DEFAULT 'default',
                                ticker TEXT, quantity REAL, avg_cost REAL, updated_at TEXT,
                                UNIQUE (user_id, ticker));
        INSERT INTO watchlist VALUES ('1','default','MSFT','2026-01-02'),
                                     ('2','default','AAPL','2026-01-01'),
                                     ('3','other','TSLA','2026-01-01');
        INSERT INTO positions VALUES ('a','default','AAPL',1,1,'x'),
                                     ('b','default','PYPL',1,1,'x');
        """
    )
    yield c
    c.close()


def test_tracked_tickers_is_union_in_watchlist_order(conn):
    assert tracked_tickers(conn) == ["AAPL", "MSFT", "PYPL"]
    assert tracked_tickers(conn, "other") == ["TSLA"]


async def test_release_if_unused(conn):
    cache = PriceCache()
    src = SimulatorDataSource(cache, rng=np.random.default_rng(0))
    await src.start(tracked_tickers(conn))
    await src.stop()

    conn.execute("DELETE FROM watchlist WHERE ticker = 'AAPL'")
    await release_if_unused(src, conn, "AAPL")  # still held
    assert "AAPL" in cache

    conn.execute("DELETE FROM positions WHERE ticker = 'PYPL'")
    await release_if_unused(src, conn, "PYPL")  # not on watchlist, sold
    assert "PYPL" not in cache and "PYPL" not in src.get_tickers()

    conn.execute("DELETE FROM positions WHERE ticker = 'AAPL'")
    await release_if_unused(src, conn, "AAPL")
    assert "AAPL" not in cache

    await release_if_unused(src, conn, "MSFT")  # on watchlist
    assert "MSFT" in cache
