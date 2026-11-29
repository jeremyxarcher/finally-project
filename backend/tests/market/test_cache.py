"""Tests for PriceCache."""

from app.market.cache import PriceCache


class TestPriceCache:
    """Unit tests for the PriceCache."""

    def test_update_and_get(self):
        """Test updating and getting a price."""
        cache = PriceCache()
        update = cache.update("AAPL", 190.50)
        assert update.ticker == "AAPL"
        assert update.price == 190.50
        assert cache.get("AAPL") == update

    def test_first_update_is_flat(self):
        """Test that the first update has flat direction."""
        cache = PriceCache()
        update = cache.update("AAPL", 190.50)
        assert update.direction == "flat"
        assert update.previous_price == 190.50

    def test_direction_up(self):
        """Test price update with upward direction."""
        cache = PriceCache()
        cache.update("AAPL", 190.00)
        update = cache.update("AAPL", 191.00)
        assert update.direction == "up"
        assert update.change == 1.00

    def test_direction_down(self):
        """Test price update with downward direction."""
        cache = PriceCache()
        cache.update("AAPL", 190.00)
        update = cache.update("AAPL", 189.00)
        assert update.direction == "down"
        assert update.change == -1.00

    def test_remove(self):
        """Test removing a ticker from cache."""
        cache = PriceCache()
        cache.update("AAPL", 190.00)
        cache.remove("AAPL")
        assert cache.get("AAPL") is None

    def test_remove_nonexistent(self):
        """Test removing a ticker that doesn't exist."""
        cache = PriceCache()
        cache.remove("AAPL")  # Should not raise

    def test_get_all(self):
        """Test getting all prices."""
        cache = PriceCache()
        cache.update("AAPL", 190.00)
        cache.update("GOOGL", 175.00)
        all_prices = cache.get_all()
        assert set(all_prices.keys()) == {"AAPL", "GOOGL"}

    def test_version_increments(self):
        """Test that version counter increments."""
        cache = PriceCache()
        v0 = cache.version
        cache.update("AAPL", 190.00)
        assert cache.version == v0 + 1
        cache.update("AAPL", 191.00)
        assert cache.version == v0 + 2

    def test_get_price_convenience(self):
        """Test the convenience get_price method."""
        cache = PriceCache()
        cache.update("AAPL", 190.50)
        assert cache.get_price("AAPL") == 190.50
        assert cache.get_price("NOPE") is None

    def test_len(self):
        """Test __len__ method."""
        cache = PriceCache()
        assert len(cache) == 0
        cache.update("AAPL", 190.00)
        assert len(cache) == 1
        cache.update("GOOGL", 175.00)
        assert len(cache) == 2

    def test_contains(self):
        """Test __contains__ method."""
        cache = PriceCache()
        cache.update("AAPL", 190.00)
        assert "AAPL" in cache
        assert "GOOGL" not in cache

    def test_custom_timestamp(self):
        """Test updating with a custom timestamp."""
        cache = PriceCache()
        custom_ts = 1234567890.0
        update = cache.update("AAPL", 190.50, timestamp=custom_ts)
        assert update.timestamp == custom_ts

    def test_price_rounding(self):
        """Prices are rounded to 4 decimal places (sub-dollar tickers keep precision)."""
        cache = PriceCache()
        update = cache.update("AAPL", 190.123456)
        assert update.price == 190.1235
        assert cache.update("PENNY", 0.00456).price == 0.0046

    def test_timestamp_zero_is_kept(self):
        """0.0 is a valid timestamp, not 'missing' (REVIEW C6)."""
        cache = PriceCache()
        assert cache.update("AAPL", 1.0, timestamp=0.0).timestamp == 0.0

    def test_remove_bumps_version_only_when_present(self):
        cache = PriceCache()
        cache.update("AAPL", 1.0)
        v = cache.version
        cache.remove("AAPL")
        assert cache.version == v + 1
        cache.remove("AAPL")
        assert cache.version == v + 1

    def test_last_updated(self):
        cache = PriceCache()
        assert cache.last_updated is None
        cache.update("AAPL", 1.0, timestamp=100.0)
        cache.update("MSFT", 1.0, timestamp=50.0)  # older: does not move it back
        assert cache.last_updated == 100.0
        cache.update("AAPL", 1.1, timestamp=200.0)
        assert cache.last_updated == 200.0

    def test_change_from_previous_tick(self):
        cache = PriceCache()
        cache.update("A", 10)
        u = cache.update("A", 11)
        assert (u.previous_price, u.direction, u.change, u.change_percent) == (10, "up", 1.0, 10.0)

    def test_get_all_is_a_copy(self):
        cache = PriceCache()
        cache.update("AAPL", 1.0)
        snapshot = cache.get_all()
        snapshot.clear()
        assert "AAPL" in cache

    def test_thread_safety(self):
        """Concurrent writers from threads (Massive uses to_thread) do not lose updates."""
        import threading

        cache = PriceCache()

        def writer(t):
            for i in range(1000):
                cache.update(t, 100 + i)

        threads = [threading.Thread(target=writer, args=(f"T{n}",)) for n in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert cache.version == 8000
        assert len(cache) == 8
