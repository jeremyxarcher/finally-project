"""Integration tests for SimulatorDataSource."""

import asyncio
import logging

import numpy as np
import pytest

from app.market.cache import PriceCache
from app.market.seed_prices import SEED_PRICES
from app.market.simulator import GBMSimulator, SimulatorDataSource


@pytest.mark.asyncio
class TestSimulatorDataSource:
    """Integration tests for the SimulatorDataSource."""

    async def test_start_populates_cache(self):
        """Test that start() immediately populates the cache."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start(["AAPL", "GOOGL"])

        # Cache should have seed prices immediately (before first loop tick)
        assert cache.get("AAPL") is not None
        assert cache.get("GOOGL") is not None

        await source.stop()

    async def test_prices_update_over_time(self):
        """Test that prices are updated periodically."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.05)
        await source.start(["AAPL"])

        initial_version = cache.version
        await asyncio.sleep(0.3)  # Several update cycles

        # Version should have incremented (prices updated)
        assert cache.version > initial_version

        await source.stop()

    async def test_stop_is_clean(self):
        """Test that stop() is clean and idempotent."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start(["AAPL"])
        await source.stop()
        # Double stop should not raise
        await source.stop()

    async def test_add_ticker(self):
        """Test adding a ticker dynamically."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start(["AAPL"])

        await source.add_ticker("TSLA")
        assert "TSLA" in source.get_tickers()
        assert cache.get("TSLA") is not None

        await source.stop()

    async def test_remove_ticker(self):
        """Test removing a ticker."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start(["AAPL", "TSLA"])

        await source.remove_ticker("TSLA")
        assert "TSLA" not in source.get_tickers()
        assert cache.get("TSLA") is None

        await source.stop()

    async def test_get_tickers(self):
        """Test getting the list of active tickers."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start(["AAPL", "GOOGL"])

        tickers = source.get_tickers()
        assert set(tickers) == {"AAPL", "GOOGL"}

        await source.stop()

    async def test_empty_start(self):
        """Test starting with no tickers."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1)
        await source.start([])

        assert len(cache) == 0
        assert source.get_tickers() == []

        await source.stop()

    async def test_exception_resilience(self):
        """Test that simulator continues running after errors."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.05)

        # Start with a valid ticker
        await source.start(["AAPL"])

        # Wait for some updates
        await asyncio.sleep(0.15)

        # Task should still be running
        assert source._task is not None
        assert not source._task.done()

        await source.stop()

    async def test_custom_update_interval(self):
        """Test using a custom update interval."""
        cache = PriceCache()
        source = SimulatorDataSource(price_cache=cache, update_interval=0.01)
        await source.start(["AAPL"])

        initial_version = cache.version
        await asyncio.sleep(0.05)  # Should get ~5 updates

        # Should have multiple updates with fast interval
        assert cache.version > initial_version + 2

        await source.stop()

    async def test_custom_event_probability(self):
        """Test creating source with custom event probability."""
        cache = PriceCache()
        # Very high event probability for testing
        source = SimulatorDataSource(price_cache=cache, update_interval=0.1, event_probability=1.0)
        await source.start(["AAPL"])

        # Just verify it starts and stops cleanly
        await asyncio.sleep(0.2)
        await source.stop()


class TestSimulatorDataSourceContract:
    """Lifecycle rules from MARKET_DATA_DESIGN.md §6/§8 (REVIEW C7, C8)."""

    def make(self, **kw):
        cache = PriceCache()
        kw.setdefault("update_interval", 0.01)
        kw.setdefault("rng", np.random.default_rng(0))
        return SimulatorDataSource(cache, **kw), cache

    async def test_name(self):
        assert SimulatorDataSource.name == "simulator"

    async def test_start_twice_raises(self):
        src, _ = self.make()
        await src.start(["AAPL"])
        with pytest.raises(RuntimeError):
            await src.start(["AAPL"])
        await src.stop()

    async def test_start_primes_with_seed_and_flat(self):
        src, cache = self.make()
        await src.start(["AAPL", "MSFT"])
        u = cache.get("AAPL")
        assert u.price == SEED_PRICES["AAPL"] and u.direction == "flat"
        await src.stop()

    async def test_add_before_start_warns_and_queues(self, caplog):
        src, cache = self.make()
        with caplog.at_level(logging.WARNING):
            await src.add_ticker("PYPL")
        assert "before start" in caplog.text
        assert src.get_tickers() == ["PYPL"]
        await src.start(["AAPL"])
        assert src.get_tickers() == ["AAPL", "PYPL"]
        assert cache.get("PYPL") is not None
        await src.stop()

    async def test_remove_pending_before_start(self):
        src, _ = self.make()
        await src.add_ticker("PYPL")
        await src.remove_ticker("PYPL")
        assert src.get_tickers() == []

    async def test_duplicate_add_does_not_bump_version(self):
        src, cache = self.make()
        await src.start(["AAPL"])
        await src.stop()
        v = cache.version
        await src.add_ticker("AAPL")
        assert cache.version == v

    async def test_unknown_ticker_priced_immediately_in_range(self):
        src, cache = self.make()
        await src.start([])
        await src.add_ticker("ZZZQ")
        assert 50 <= cache.get_price("ZZZQ") <= 300
        await src.stop()

    async def test_one_timestamp_per_tick(self):
        src, cache = self.make()
        await src.start(["AAPL", "MSFT", "JPM"])
        await asyncio.sleep(0.05)
        await src.stop()
        assert len({u.timestamp for u in cache.get_all().values()}) == 1

    async def test_dt_follows_update_interval(self):
        src, _ = self.make(update_interval=0.01)
        assert src._dt == pytest.approx(0.01 / GBMSimulator.TRADING_SECONDS_PER_YEAR)
        src2, _ = self.make(update_interval=0.01, dt=1e-3)
        assert src2._dt == 1e-3

    async def test_stop_freezes_cache(self):
        src, cache = self.make()
        await src.start(["AAPL"])
        await asyncio.sleep(0.05)
        await src.stop()
        v = cache.version
        await asyncio.sleep(0.05)
        assert cache.version == v

    async def test_loop_survives_step_exception(self, caplog):
        src, cache = self.make()
        await src.start(["AAPL"])
        real_step = src._sim.step
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("boom")
            return real_step()

        src._sim.step = flaky
        v = cache.version
        await asyncio.sleep(0.08)
        assert "Simulator step failed" in caplog.text
        assert not src._task.done()
        assert cache.version > v
        await src.stop()

    async def test_seeded_sources_reproducible(self):
        a, ca = self.make(event_probability=0.0, rng=np.random.default_rng(11))
        b, cb = self.make(event_probability=0.0, rng=np.random.default_rng(11))
        await a.start(["AAPL", "ZZZ"])
        await b.start(["AAPL", "ZZZ"])
        await a.stop()
        await b.stop()
        assert ca.get_price("ZZZ") == cb.get_price("ZZZ")
