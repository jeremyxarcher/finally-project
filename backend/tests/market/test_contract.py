"""Contract tests run against BOTH sources."""

import asyncio

import numpy as np
import pytest

from app.market import PriceCache
from app.market.massive_client import MassiveDataSource
from app.market.simulator import SimulatorDataSource

from .fakes import FakeMassiveClient, snapshot_json

TICKERS = ["AAPL", "MSFT", "PYPL"]


def make_simulator(cache):
    return SimulatorDataSource(
        cache, update_interval=0.01, event_probability=0.0, rng=np.random.default_rng(42)
    )


def make_massive(cache):
    fake = FakeMassiveClient({t: snapshot_json(t, last=100.0 + i) for i, t in enumerate(TICKERS)})
    return MassiveDataSource("test-key", cache, poll_interval=0.01, client=fake)


@pytest.fixture(params=[make_simulator, make_massive], ids=["simulator", "massive"])
async def source_and_cache(request):
    cache = PriceCache()
    source = request.param(cache)
    yield source, cache
    await source.stop()


async def test_start_primes_cache(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL", "MSFT"])
    assert cache.get_price("AAPL") is not None and cache.get_price("MSFT") is not None
    assert source.get_tickers() == ["AAPL", "MSFT"]


async def test_start_twice_raises(source_and_cache):
    source, _ = source_and_cache
    await source.start(["AAPL"])
    with pytest.raises(RuntimeError):
        await source.start(["AAPL"])


async def test_add_ticker_prices_immediately_and_is_idempotent(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL"])
    await source.add_ticker("PYPL")
    assert cache.get("PYPL") is not None
    await source.add_ticker("PYPL")
    assert source.get_tickers().count("PYPL") == 1


async def test_add_before_start_is_queued(source_and_cache):
    source, cache = source_and_cache
    await source.add_ticker("PYPL")
    await source.start(["AAPL"])
    assert set(source.get_tickers()) == {"AAPL", "PYPL"}
    assert cache.get("PYPL") is not None


async def test_remove_evicts_and_bumps_version(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL", "MSFT"])
    await source.stop()  # freeze background writes
    v = cache.version
    await source.remove_ticker("MSFT")
    assert "MSFT" not in cache and "MSFT" not in source.get_tickers()
    assert cache.version == v + 1
    await source.remove_ticker("MSFT")  # no-op
    assert cache.version == v + 1


async def test_background_updates_then_stop_freezes(source_and_cache):
    source, cache = source_and_cache
    await source.start(["AAPL"])
    v0 = cache.version
    await asyncio.sleep(0.1)
    assert cache.version > v0
    await source.stop()
    await source.stop()  # idempotent
    v1 = cache.version
    await asyncio.sleep(0.05)
    assert cache.version == v1
