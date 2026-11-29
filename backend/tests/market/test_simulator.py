"""Tests for GBMSimulator."""

import numpy as np

from app.market.seed_prices import DEFAULT_PARAMS, SEED_PRICES, TICKER_PARAMS
from app.market.simulator import GBMSimulator


class TestGBMSimulator:
    """Unit tests for the GBM price simulator."""

    def test_step_returns_all_tickers(self):
        """Test that step() returns prices for all tickers."""
        sim = GBMSimulator(tickers=["AAPL", "GOOGL"])
        result = sim.step()
        assert set(result.keys()) == {"AAPL", "GOOGL"}

    def test_prices_are_positive(self):
        """GBM prices can never go negative (exp() is always positive)."""
        sim = GBMSimulator(tickers=["AAPL"])
        for _ in range(10_000):
            prices = sim.step()
            assert prices["AAPL"] > 0

    def test_initial_prices_match_seeds(self):
        """Test that initial prices match seed prices."""
        sim = GBMSimulator(tickers=["AAPL"])
        # Before any step, price should be the seed price
        assert sim.get_price("AAPL") == SEED_PRICES["AAPL"]

    def test_add_ticker(self):
        """Test adding a ticker dynamically."""
        sim = GBMSimulator(tickers=["AAPL"])
        sim.add_ticker("TSLA")
        result = sim.step()
        assert "TSLA" in result

    def test_remove_ticker(self):
        """Test removing a ticker."""
        sim = GBMSimulator(tickers=["AAPL", "GOOGL"])
        sim.remove_ticker("GOOGL")
        result = sim.step()
        assert "GOOGL" not in result
        assert "AAPL" in result

    def test_add_duplicate_is_noop(self):
        """Test that adding a duplicate ticker is a no-op."""
        sim = GBMSimulator(tickers=["AAPL"])
        sim.add_ticker("AAPL")
        assert len(sim._tickers) == 1

    def test_remove_nonexistent_is_noop(self):
        """Test that removing a non-existent ticker is a no-op."""
        sim = GBMSimulator(tickers=["AAPL"])
        sim.remove_ticker("NOPE")  # Should not raise

    def test_unknown_ticker_gets_random_seed_price(self):
        """Test that unknown tickers get random seed prices."""
        sim = GBMSimulator(tickers=["ZZZZ"])
        price = sim.get_price("ZZZZ")
        assert price is not None
        assert 50.0 <= price <= 300.0

    def test_empty_step(self):
        """Test stepping with no tickers."""
        sim = GBMSimulator(tickers=[])
        result = sim.step()
        assert result == {}

    def test_prices_change_over_time(self):
        """After many steps, prices should have drifted from their seeds."""
        sim = GBMSimulator(tickers=["AAPL"])
        initial_price = sim.get_price("AAPL")

        for _ in range(1000):
            sim.step()

        final_price = sim.get_price("AAPL")
        # Price should have changed (extremely unlikely to be exactly the seed)
        assert final_price != initial_price

    def test_cholesky_rebuilds_on_add(self):
        """Test that Cholesky matrix is rebuilt when tickers are added."""
        sim = GBMSimulator(tickers=["AAPL"])
        assert sim._cholesky is None  # Only 1 ticker, no correlation matrix
        sim.add_ticker("GOOGL")
        assert sim._cholesky is not None  # Now 2 tickers, matrix exists

    def test_cholesky_none_with_one_ticker(self):
        """Test that Cholesky is None with only one ticker."""
        sim = GBMSimulator(tickers=["AAPL"])
        assert sim._cholesky is None

    def test_get_price_returns_none_for_unknown(self):
        """Test that get_price returns None for unknown ticker."""
        sim = GBMSimulator(tickers=["AAPL"])
        assert sim.get_price("UNKNOWN") is None

    def test_pairwise_correlation_tech_stocks(self):
        """Test that tech stocks have high correlation."""
        corr = GBMSimulator._pairwise_correlation("AAPL", "GOOGL")
        assert corr == 0.6

    def test_pairwise_correlation_finance_stocks(self):
        """Test that finance stocks have moderate correlation."""
        corr = GBMSimulator._pairwise_correlation("JPM", "V")
        assert corr == 0.5

    def test_pairwise_correlation_tsla(self):
        """Test that TSLA has lower correlation with everything."""
        corr = GBMSimulator._pairwise_correlation("TSLA", "AAPL")
        assert corr == 0.3
        corr = GBMSimulator._pairwise_correlation("TSLA", "JPM")
        assert corr == 0.3

    def test_pairwise_correlation_cross_sector(self):
        """Test cross-sector correlation."""
        corr = GBMSimulator._pairwise_correlation("AAPL", "JPM")
        assert corr == 0.3

    def test_default_dt_is_reasonable(self):
        """Test that default dt is a reasonable small value."""
        assert 0 < GBMSimulator.DEFAULT_DT < 0.0001

    def test_step_returns_unrounded_floats(self):
        """step() is unrounded; the cache rounds to 4 dp (REVIEW C10)."""
        sim = GBMSimulator(["AAPL", "MSFT"], event_probability=0, rng=np.random.default_rng(1))
        prices = [sim.step() for _ in range(20)]
        assert any(round(p, 2) != p for p in prices[-1].values())


DEFAULTS = ["AAPL", "GOOGL", "MSFT", "AMZN", "TSLA", "NVDA", "META", "JPM", "V", "NFLX"]


class TestGBMDeterminismAndMaths:
    def test_seeded_runs_are_identical(self):
        a = GBMSimulator(["AAPL", "MSFT", "ZZZ"], rng=np.random.default_rng(1))
        b = GBMSimulator(["AAPL", "MSFT", "ZZZ"], rng=np.random.default_rng(1))
        assert a.get_price("ZZZ") == b.get_price("ZZZ")  # random seed price too
        assert [a.step() for _ in range(200)] == [b.step() for _ in range(200)]

    def test_different_seeds_diverge(self):
        a = GBMSimulator(["AAPL"], rng=np.random.default_rng(1))
        b = GBMSimulator(["AAPL"], rng=np.random.default_rng(2))
        assert a.step() != b.step()

    def test_log_return_mean_and_std(self):
        """With dt=1/252 the log-returns match (mu - sigma^2/2)dt and sigma*sqrt(dt)."""
        dt = 1 / 252
        sim = GBMSimulator(["MSFT"], dt=dt, event_probability=0, rng=np.random.default_rng(3))
        mu, sigma = TICKER_PARAMS["MSFT"]["mu"], TICKER_PARAMS["MSFT"]["sigma"]
        prev = sim.get_price("MSFT")
        rets = []
        for _ in range(50_000):
            p = sim.step()["MSFT"]
            rets.append(np.log(p / prev))
            prev = p
        rets = np.array(rets)
        expected_sd = sigma * np.sqrt(dt)
        assert abs(rets.std() - expected_sd) / expected_sd < 0.02
        # mean: standard error is sd/sqrt(n) ~ 5.6e-5; allow 4 SE
        assert abs(rets.mean() - (mu - sigma**2 / 2) * dt) < 4 * expected_sd / np.sqrt(len(rets))

    def test_empirical_correlations(self):
        sim = GBMSimulator(
            ["AAPL", "MSFT", "JPM", "V", "TSLA"],
            dt=1 / 252,
            event_probability=0,
            rng=np.random.default_rng(7),
        )
        tickers = sim.get_tickers()
        prev = {t: sim.get_price(t) for t in tickers}
        rows = []
        for _ in range(20_000):
            p = sim.step()
            rows.append([np.log(p[t] / prev[t]) for t in tickers])
            prev = p
        r = np.corrcoef(np.array(rows).T)
        assert abs(r[0, 1] - 0.6) < 0.03  # AAPL/MSFT tech
        assert abs(r[2, 3] - 0.5) < 0.03  # JPM/V finance
        assert abs(r[0, 4] - 0.3) < 0.03  # AAPL/TSLA
        assert abs(r[0, 2] - 0.3) < 0.03  # AAPL/JPM cross-sector

    def test_cholesky_builds_for_70_tickers(self):
        sim = GBMSimulator(DEFAULTS + [f"X{i}" for i in range(60)], rng=np.random.default_rng(0))
        assert sim._cholesky.shape == (70, 70)
        corr = sim._cholesky @ sim._cholesky.T
        assert np.allclose(np.diag(corr), 1.0)
        assert np.linalg.eigvalsh(corr).min() > 0

    def test_events_always_fire_with_probability_one(self):
        """With p=1 every tick moves 2-5% (GBM noise alone is ~0.006%)."""
        sim = GBMSimulator(["AAPL"], event_probability=1.0, rng=np.random.default_rng(5))
        prev = sim.get_price("AAPL")
        for _ in range(200):
            p = sim.step()["AAPL"]
            move = abs(p / prev - 1)
            assert 0.019 < move < 0.051
            prev = p

    def test_no_events_means_small_moves(self):
        sim = GBMSimulator(["TSLA"], event_probability=0.0, rng=np.random.default_rng(5))
        prev = sim.get_price("TSLA")
        for _ in range(1000):
            p = sim.step()["TSLA"]
            assert abs(p / prev - 1) < 0.001
            prev = p

    def test_prices_stay_positive_with_high_vol_and_events(self):
        sim = GBMSimulator(
            ["TSLA"], dt=1 / 252, event_probability=0.5, rng=np.random.default_rng(9)
        )
        for _ in range(20_000):
            assert sim.step()["TSLA"] > 0

    def test_state_stays_in_sync_after_add_remove(self):
        sim = GBMSimulator(["AAPL", "MSFT", "JPM"], rng=np.random.default_rng(0))
        sim.add_ticker("PYPL")
        sim.remove_ticker("MSFT")
        assert sim.get_tickers() == ["AAPL", "JPM", "PYPL"]
        assert set(sim._prices) == set(sim._params) == set(sim.get_tickers())
        assert sim._cholesky.shape == (3, 3)
        sim.remove_ticker("JPM")
        sim.remove_ticker("PYPL")
        assert sim._cholesky is None

    def test_unknown_ticker_params_are_default_and_independent(self):
        sim = GBMSimulator(["AAPL", "ZZZ"], rng=np.random.default_rng(0))
        assert sim._params["ZZZ"] == DEFAULT_PARAMS
        assert sim._params["AAPL"] == TICKER_PARAMS["AAPL"]
        sim._params["AAPL"]["sigma"] = 9.0
        sim._params["ZZZ"]["sigma"] = 9.0
        assert TICKER_PARAMS["AAPL"]["sigma"] != 9.0  # per-ticker copy
        assert DEFAULT_PARAMS["sigma"] != 9.0

    def test_readded_known_ticker_gets_seed_price(self):
        sim = GBMSimulator(["AAPL", "MSFT"], rng=np.random.default_rng(0))
        for _ in range(100):
            sim.step()
        sim.remove_ticker("AAPL")
        sim.add_ticker("AAPL")
        assert sim.get_price("AAPL") == SEED_PRICES["AAPL"]

    def test_all_default_tickers_have_seed_and_params(self):
        for t in DEFAULTS:
            assert t in SEED_PRICES and t in TICKER_PARAMS
