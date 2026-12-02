import unittest
from datetime import datetime, timedelta, timezone

from app import portfolio_sim
from app.portfolio_sim import simulate_portfolio
from app.validation import (
    block_bootstrap_ci,
    minimum_detectable_edge,
    significance_summary,
    validation_config_key,
    validation_verdict,
)

# 14:30 UTC is 09:30 in New York on 6 November 2026.
START = datetime(2026, 11, 6, 14, 30, tzinfo=timezone.utc)


def bars_from(closes, start=START, spread=0.001):
    bars = []
    for index in range(len(closes)):
        close = closes[index]
        bars.append({
            "ts": start + timedelta(minutes=index),
            "open": close,
            "high": close * (1 + spread),
            "low": close * (1 - spread),
            "close": close,
        })
    return bars


def breakout_path():
    return ([100.0] * 30 + [100.0 + index for index in range(1, 11)]
            + [110.0] * 10 + [110.0 - index for index in range(1, 21)] + [90.0] * 10)


BASE = {
    "starting_equity": 100_000.0,
    "intraday_entry_start_minutes": 0,
    "intraday_entry_cutoff_minutes": 0,
    "intraday_flatten_minutes": 0,
    "cost_bps_per_side": 0.0,
}


class PortfolioSimulationTests(unittest.TestCase):
    def test_single_symbol_take_profit_and_portfolio_metrics(self):
        result = simulate_portfolio({"AAPL": bars_from(breakout_path())}, BASE)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["metrics"]["closed_trades"], 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "take_profit")
        self.assertAlmostEqual(trade["gross_return_pct"], 4.0, places=6)
        self.assertLessEqual(trade["entry_price"] * trade["quantity"], 5_000.0 + 1e-6)
        for key in ("total_return_pct", "max_drawdown_pct", "sharpe_annualized",
                    "average_exposure_pct", "turnover_ratio", "cost_drag_pct"):
            self.assertIn(key, result["metrics"])
        self.assertGreater(result["metrics"]["average_exposure_pct"], 0)

    def test_stop_exit_fills_at_the_protective_price(self):
        closes = [100.0] * 30 + [100.0 + index for index in range(1, 11)]
        bars = bars_from(closes)
        bars.append({"ts": bars[-1]["ts"] + timedelta(minutes=1), "open": 108.0,
                     "high": 108.0, "low": 90.0, "close": 95.0})
        result = simulate_portfolio({"AAPL": bars}, {**BASE, "take_profit_pct": 0.20})

        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertAlmostEqual(trade["exit_price"], round(trade["entry_price"] * 0.98, 2))
        self.assertLess(trade["gross_return_pct"], 0)

    def test_pool_budget_caps_total_exposure(self):
        config = {**BASE, "max_symbol_exposure_pct": 0.25, "max_sector_exposure_pct": 1.0}
        symbols = {symbol: bars_from(breakout_path()) for symbol in ("AAPL", "MSFT", "NVDA")}
        result = simulate_portfolio(symbols, config)

        self.assertGreater(len(result["trades"]), 0)
        self.assertLessEqual(result["metrics"]["average_exposure_pct"], 20.0 + 1e-6)

    def test_end_of_day_flatten_closes_open_intraday_positions(self):
        closes = ([100.0] * 30 + [100.0 + index for index in range(1, 11)]
                  + [110.0 + 0.05 * index for index in range(60)])
        result = simulate_portfolio(
            {"AAPL": bars_from(closes, start=datetime(2026, 11, 6, 19, 30,
                                                      tzinfo=timezone.utc))},
            {**BASE, "intraday_flatten_minutes": 10,
             "take_profit_pct": 0.50, "stop_loss_pct": 0.20},
        )

        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0]["exit_reason"], "eod_flatten")

    def test_entry_cutoff_prevents_late_entries(self):
        # 18:30 UTC is 13:30 ET: the crossover lands inside the last 30 minutes.
        closes = [100.0] * 120 + [100.0 + index for index in range(1, 11)] + [110.0] * 20
        result = simulate_portfolio(
            {"AAPL": bars_from(closes, start=datetime(2026, 11, 6, 18, 30,
                                                      tzinfo=timezone.utc))},
            {**BASE, "intraday_entry_cutoff_minutes": 30},
        )

        self.assertEqual(result["trades"], [])

    def test_no_data_returns_a_stable_shape(self):
        result = simulate_portfolio({}, BASE)
        self.assertEqual(result["status"], "no_data")
        self.assertEqual(result["trades"], [])
        self.assertIn("significance", result)

    def test_protective_only_style_holds_through_a_reverse_crossover(self):
        closes = ([100.0] * 30 + [100.0 + index for index in range(1, 11)]
                  + [110.0] * 360)
        config = {**BASE, "take_profit_pct": 0.50, "stop_loss_pct": 0.20,
                  "intraday_flatten_minutes": 10}

        with_signal = simulate_portfolio({"AAPL": bars_from(closes)}, config)
        protective = simulate_portfolio(
            {"AAPL": bars_from(closes)}, {**config, "exit_style": "protective_only"})

        self.assertEqual(with_signal["trades"][0]["exit_reason"], "signal")
        self.assertEqual(len(protective["trades"]), 1)
        self.assertEqual(protective["trades"][0]["exit_reason"], "eod_flatten")

    def test_trailing_style_ratchets_the_stop(self):
        closes = [100.0] * 30 + [100.0 + index for index in range(1, 11)]
        bars = bars_from(closes)
        bars.append({"ts": bars[-1]["ts"] + timedelta(minutes=1), "open": 108.0,
                     "high": 108.0, "low": 100.0, "close": 100.0})
        result = simulate_portfolio(
            {"AAPL": bars},
            {**BASE, "exit_style": "trailing", "trailing_stop_pct": 0.02,
             "take_profit_pct": 0.50, "stop_loss_pct": 0.20},
        )

        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "trailing_stop")
        self.assertAlmostEqual(trade["exit_price"], round(110.0 * 1.001 * 0.98, 2), places=2)

    def test_resampling_reduces_bars(self):
        result = simulate_portfolio(
            {"AAPL": bars_from(breakout_path())}, {**BASE, "resample_minutes": 5})
        expected = -(-len(breakout_path()) // 5)
        self.assertEqual(result["period"]["bars"], expected)

    def test_split_reports_in_sample_and_out_of_sample_sections(self):
        result = simulate_portfolio({"AAPL": bars_from(breakout_path())}, BASE)

        self.assertEqual(result["split_fraction"], 0.7)
        in_sample = result["in_sample"]
        out_of_sample = result["out_of_sample"]
        self.assertEqual(in_sample["trades"] + out_of_sample["trades"],
                         result["metrics"]["closed_trades"])
        self.assertAlmostEqual(in_sample["equity"]["final"],
                               out_of_sample["equity"]["starting"])
        self.assertIn("significance", in_sample)
        self.assertIn("significance", out_of_sample)
        self.assertIn("benchmark", in_sample)
        self.assertIn("benchmark", out_of_sample)
        self.assertEqual(in_sample["trades"], 1)
        self.assertEqual(out_of_sample["trades"], 0)

    def test_split_fraction_outside_the_supported_range_is_rejected(self):
        for value in (0.4, 1.05):
            with self.assertRaises(ValueError):
                simulate_portfolio({"AAPL": bars_from(breakout_path())},
                                   {**BASE, "split_fraction": value})

    def test_split_fraction_of_one_scores_everything_out_of_sample(self):
        result = simulate_portfolio({"AAPL": bars_from(breakout_path())},
                                    {**BASE, "split_fraction": 1.0})
        self.assertEqual(result["in_sample"]["significance"]["n"], 0)
        self.assertGreater(result["out_of_sample"]["significance"]["n"], 0)

    def test_opening_range_breakout_enters_after_the_range(self):
        window = [100.5] * 15
        after = [101.5 + 0.01 * index for index in range(366)]
        result = simulate_portfolio(
            {"AAPL": bars_from(window + after)},
            {"starting_equity": 100_000.0, "intraday_entry_start_minutes": 0, "intraday_entry_cutoff_minutes": 0,
             "intraday_flatten_minutes": 10, "take_profit_pct": 0.5,
             "stop_loss_pct": 0.2, "cost_bps_per_side": 0.0,
             "premise": "opening_range_breakout", "opening_range_minutes": 15},
        )

        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "eod_flatten")
        entry_hour = datetime.fromisoformat(trade["entry_ts"]).astimezone(
            timezone(timedelta(hours=-5)))
        self.assertGreaterEqual(entry_hour.hour * 60 + entry_hour.minute, 9 * 60 + 45)

    def test_gap_up_enters_on_the_opening_gap(self):
        day_one = bars_from([100.0] * 20, start=datetime(
            2026, 11, 6, 14, 30, tzinfo=timezone.utc))
        day_two = bars_from([101.5 + 0.01 * index for index in range(381)],
                            start=datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc))
        day_two[0]["open"] = 101.0  # 1% above the prior close
        result = simulate_portfolio(
            {"AAPL": day_one + day_two},
            {"starting_equity": 100_000.0, "intraday_entry_start_minutes": 0, "intraday_entry_cutoff_minutes": 0,
             "intraday_flatten_minutes": 10, "take_profit_pct": 0.5,
             "stop_loss_pct": 0.2, "cost_bps_per_side": 0.0,
             "premise": "gap_up", "gap_up_pct": 0.005},
        )

        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["exit_reason"], "eod_flatten")
        self.assertTrue(trade["entry_ts"].startswith("2026-11-09"))

    def test_gap_premise_ignores_the_post_open_guard(self):
        day_one = bars_from([100.0] * 20, start=datetime(
            2026, 11, 6, 14, 30, tzinfo=timezone.utc))
        day_two = bars_from([101.5 + 0.01 * index for index in range(381)],
                            start=datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc))
        day_two[0]["open"] = 101.0
        result = simulate_portfolio(
            {"AAPL": day_one + day_two},
            {"starting_equity": 100_000.0, "intraday_entry_start_minutes": 5, "intraday_entry_cutoff_minutes": 0,
             "intraday_flatten_minutes": 10, "take_profit_pct": 0.5,
             "stop_loss_pct": 0.2, "cost_bps_per_side": 0.0,
             "premise": "gap_up", "gap_up_pct": 0.005},
        )

        self.assertEqual(len(result["trades"]), 1)
        self.assertTrue(result["trades"][0]["entry_ts"].startswith("2026-11-09"))

    def test_fractional_sizing_is_scale_invariant(self):
        bars = bars_from(breakout_path())
        small = simulate_portfolio(
            {"AAPL": bars}, {**BASE, "starting_equity": 50_000.0})
        large = simulate_portfolio(
            {"AAPL": bars}, {**BASE, "starting_equity": 100_000.0})

        self.assertEqual(
            [round(trade["net_return_pct"], 9) for trade in small["trades"]],
            [round(trade["net_return_pct"], 9) for trade in large["trades"]],
        )

    def test_whole_share_mode_still_rounds_quantities(self):
        result = simulate_portfolio(
            {"AAPL": bars_from(breakout_path())},
            {**BASE, "fractional_shares": False},
        )
        self.assertGreater(len(result["trades"]), 0)
        self.assertTrue(all(float(trade["quantity"]).is_integer()
                            for trade in result["trades"]))

    def test_starting_equity_is_required(self):
        with self.assertRaises(ValueError):
            simulate_portfolio({"AAPL": bars_from(breakout_path())},
                               {"cost_bps_per_side": 0.0})

    def test_invalid_premise_is_rejected(self):
        with self.assertRaises(ValueError):
            simulate_portfolio({"AAPL": bars_from(breakout_path())},
                               {**BASE, "premise": "magic"})

    def test_invalid_exit_style_is_rejected(self):
        with self.assertRaises(ValueError):
            simulate_portfolio({"AAPL": bars_from(breakout_path())},
                               {**BASE, "exit_style": "magic"})

    def test_trailing_requires_a_trail_distance(self):
        with self.assertRaises(ValueError):
            simulate_portfolio({"AAPL": bars_from(breakout_path())},
                               {**BASE, "exit_style": "trailing"})

    def test_reports_benchmark_relative_excess_for_full_and_oos(self):
        result = simulate_portfolio({"AAPL": bars_from(breakout_path())}, BASE)

        self.assertIn("ci_above_zero", result["benchmark_relative"])
        self.assertGreater(result["benchmark_relative"]["periods"], 0)
        self.assertIn("benchmark_relative", result["out_of_sample"])

    def test_benchmark_reports_exposure_matched_return(self):
        result = simulate_portfolio({"AAPL": bars_from(breakout_path())}, BASE)
        benchmark = result["benchmark"]
        exposure = result["metrics"]["average_exposure_pct"]
        self.assertAlmostEqual(
            benchmark["return_at_average_exposure_pct"],
            benchmark["return_pct"] * exposure / 100.0,
            places=9,
        )
        self.assertIsNotNone(benchmark["excess_return_at_exposure_pct"])


class SignificanceTests(unittest.TestCase):
    def test_zero_mean_sample_has_a_ci_covering_zero(self):
        values = [-1.0, 1.0] * 40
        summary = significance_summary(values)
        self.assertFalse(summary["ci_excludes_zero"])
        self.assertAlmostEqual(summary["mean"], 0.0)

    def test_strong_positive_sample_excludes_zero(self):
        values = [1.0, 1.2, 0.8, 1.1, 0.9] * 20
        summary = significance_summary(values)
        self.assertTrue(summary["ci_excludes_zero"])
        self.assertTrue(summary["ci_above_zero"])
        self.assertFalse(summary["ci_below_zero"])
        self.assertGreater(summary["ci_low"], 0)

    def test_significantly_negative_sample_is_not_validated(self):
        values = [-1.0, -1.2, -0.8, -1.1, -0.9] * 20
        summary = significance_summary(values)
        self.assertTrue(summary["ci_excludes_zero"])
        self.assertTrue(summary["ci_below_zero"])
        self.assertFalse(summary["ci_above_zero"])
        self.assertFalse(validation_verdict(summary, min_trades=10))

    def test_minimum_detectable_edge_shrinks_with_more_trades(self):
        small = minimum_detectable_edge([1.0, -1.0] * 10)
        large = minimum_detectable_edge([1.0, -1.0] * 100)
        self.assertGreater(small, large)

    def test_tiny_samples_do_not_report_a_zero_width_interval(self):
        summary = significance_summary([1.0, -1.0, 2.0, -2.0])
        self.assertLess(summary["ci_low"], summary["ci_high"])

    def test_bootstrap_is_deterministic_and_reports_its_basis(self):
        values = [0.5, -0.2, 0.8, 0.1, -0.4, 0.3, 0.6, -0.1]
        first = block_bootstrap_ci(values)
        second = block_bootstrap_ci(values)
        self.assertEqual(first, second)
        self.assertEqual(first["block_size"], 5)
        self.assertEqual(first["samples"], 2000)

    def test_validation_requires_trade_count_and_positive_ci(self):
        strong = significance_summary([1.0, 1.1, 0.9, 1.2, 0.95] * 10)
        self.assertTrue(validation_verdict(strong, min_trades=10))
        self.assertFalse(validation_verdict(strong, min_trades=1000))
        weak = significance_summary([1.0, -1.0] * 20)
        self.assertFalse(validation_verdict(weak, min_trades=10))

    def test_benchmark_relative_edge_is_required_when_supplied(self):
        strong = significance_summary([1.0, 1.1, 0.9, 1.2, 0.95] * 10)
        self.assertFalse(validation_verdict(
            strong, min_trades=10, benchmark_relative={"ci_above_zero": False}))
        self.assertTrue(validation_verdict(
            strong, min_trades=10, benchmark_relative={"ci_above_zero": True}))

    def test_absolute_mandate_ignores_the_benchmark_test(self):
        strong = significance_summary([1.0, 1.1, 0.9, 1.2, 0.95] * 10)
        benchmark = {"ci_above_zero": False}
        self.assertFalse(validation_verdict(strong, 10, benchmark))
        self.assertTrue(validation_verdict(
            strong, 10, benchmark, mandate="absolute"))
        self.assertFalse(validation_verdict(
            significance_summary([1.0, -1.0] * 20), 10, None, mandate="absolute"))

    def test_unknown_mandate_is_rejected(self):
        with self.assertRaises(ValueError):
            validation_verdict(significance_summary([1.0, 2.0]), 1, mandate="magic")

    def test_mandate_changes_the_validation_key(self):
        base = {"strategy": "sma-crossover-confirmed-v1", "signal_fast_bars": 5}
        relative = validation_config_key(base)
        absolute = validation_config_key({**base, "mandate": "absolute"})
        self.assertNotEqual(relative["key"], absolute["key"])

    def test_config_key_ignores_unrelated_settings(self):
        base = {"strategy": "sma-crossover-confirmed-v1", "signal_fast_bars": 5,
                "signal_slow_bars": 20, "signal_min_spread_pct": 0.001}
        first = validation_config_key({**base, "app_version": "0.1.33"})
        second = validation_config_key({**base, "app_version": "0.2.0"})
        changed = validation_config_key({**base, "signal_fast_bars": 8})
        self.assertEqual(first["key"], second["key"])
        self.assertNotEqual(first["key"], changed["key"])

    def test_missing_simulator_keys_normalise_to_live_defaults(self):
        base = {"strategy": "sma-crossover-confirmed-v1", "signal_fast_bars": 5,
                "signal_slow_bars": 20}
        explicit = {**base, "exit_style": "signal", "min_hold_minutes": 0.0,
                    "exit_confirmation_spread_pct": 0.0, "trailing_stop_pct": 0.0,
                    "resample_minutes": 1}
        self.assertEqual(validation_config_key(base)["key"],
                         validation_config_key(explicit)["key"])

    def test_exit_variants_get_distinct_validation_keys(self):
        base = {"strategy": "sma-crossover-confirmed-v1", "signal_fast_bars": 5,
                "signal_slow_bars": 20, "exit_style": "signal"}
        variants = [
            validation_config_key({**base, "exit_style": "protective_only"})["key"],
            validation_config_key({**base, "exit_style": "trailing",
                                   "trailing_stop_pct": 0.01})["key"],
            validation_config_key({**base, "min_hold_minutes": 15})["key"],
            validation_config_key({**base, "resample_minutes": 5})["key"],
        ]
        self.assertEqual(len(set(variants + [validation_config_key(base)["key"]])), 5)


if __name__ == "__main__":
    unittest.main()

def daily_regime(closes, last_day="2026-11-05"):
    """Daily bars ending the session before START, one per consecutive day."""
    end = datetime.fromisoformat(last_day)
    return [
        {"time": (end - timedelta(days=len(closes) - 1 - index)).date().isoformat(),
         "close": close}
        for index, close in enumerate(closes)
    ]


class RegimeFilterTests(unittest.TestCase):
    def run_sim(self, regime_closes, **overrides):
        config = {**BASE, "regime_filter_enabled": True, "regime_sma": 5, **overrides}
        return simulate_portfolio(
            {"AAPL": bars_from(breakout_path())}, config,
            regime_bars=daily_regime(regime_closes))

    def test_risk_on_regime_allows_the_entry(self):
        result = self.run_sim([90.0, 90.0, 90.0, 90.0, 110.0])
        self.assertEqual(result["metrics"]["closed_trades"], 1)

    def test_risk_off_regime_blocks_the_entry(self):
        result = self.run_sim([110.0, 110.0, 110.0, 110.0, 100.0])
        self.assertEqual(result["metrics"]["closed_trades"], 0)

    def test_uses_the_prior_completed_day_not_the_current_one(self):
        # The last stored bar is the session being traded; it must be ignored.
        regime = daily_regime([90.0, 90.0, 90.0, 90.0, 90.0])
        regime[-1] = {"time": "2026-11-06", "close": 999.0}
        result = simulate_portfolio(
            {"AAPL": bars_from(breakout_path())},
            {**BASE, "regime_filter_enabled": True, "regime_sma": 5},
            regime_bars=regime)
        self.assertEqual(result["metrics"]["closed_trades"], 0)

    def test_missing_regime_history_fails_closed(self):
        result = simulate_portfolio(
            {"AAPL": bars_from(breakout_path())},
            {**BASE, "regime_filter_enabled": True, "regime_sma": 5},
            regime_bars=None)
        self.assertEqual(result["metrics"]["closed_trades"], 0)

    def test_lookup_reports_above_and_below(self):
        days, above = portfolio_sim._regime_lookup(
            [{"time": "2026-11-03", "close": 100.0},
             {"time": "2026-11-04", "close": 110.0},
             {"time": "2026-11-05", "close": 105.0}], 2)
        self.assertEqual([item.isoformat() for item in days],
                         ["2026-11-03", "2026-11-04", "2026-11-05"])
        self.assertIsNone(above[0])
        self.assertTrue(above[1])    # 110 > mean(100, 110)
        self.assertFalse(above[2])   # 105 < mean(110, 105)
        # A session uses the observation before it.
        self.assertTrue(portfolio_sim._regime_allows(
            days, above, datetime(2026, 11, 5).date()))
        self.assertFalse(portfolio_sim._regime_allows(
            days, above, datetime(2026, 11, 6).date()))
        self.assertFalse(portfolio_sim._regime_allows(
            days, above, datetime(2026, 11, 3).date()))

class SignalRankingTests(unittest.TestCase):
    def test_scores_prefer_wider_spreads_and_higher_rsi(self):
        self.assertAlmostEqual(portfolio_sim.signal_score(101.0, 100.0, "spread"), 0.01)
        self.assertEqual(portfolio_sim.signal_score(101.0, 100.0, "none"), 0.0)
        self.assertEqual(portfolio_sim.signal_score(None, 100.0, "spread"), 0.0)
        self.assertEqual(portfolio_sim.signal_score(101.0, 100.0, "rsi", 72.0), 72.0)
        self.assertEqual(portfolio_sim.signal_score(101.0, 100.0, "rsi", None), 0.0)

    def test_ordering_is_stable_without_ranking(self):
        candidates = [(0.0, "BBB", None, 0), (0.0, "AAA", None, 0)]
        self.assertEqual([c[1] for c in portfolio_sim.ordered_candidates(candidates, "none")],
                         ["BBB", "AAA"])
        self.assertEqual([c[1] for c in portfolio_sim.ordered_candidates(candidates, "spread")],
                         ["AAA", "BBB"])

    def ranked_entry(self, ranking):
        # Both cross up on the same bar; only the weakened path differs, then both
        # roll over so the chosen position closes and appears in the trade list.
        weak = ([100.0] * 30 + [100.0 + 0.1 * index for index in range(1, 11)]
                + [101.0 - 0.5 * index for index in range(1, 21)])
        strong = ([100.0] * 30 + [100.0 + 1.0 * index for index in range(1, 11)]
                  + [110.0 - 2.0 * index for index in range(1, 21)])
        config = {**BASE, "min_spread_pct": 0.0001, "min_buy_rsi": 0.0,
                  "max_open_positions": 1, "signal_ranking": ranking,
                  "intraday_allocation_pct": 0.02}
        result = simulate_portfolio({"AAA": bars_from(weak), "BBB": bars_from(strong)}, config)
        return [trade["symbol"] for trade in result["trades"]]

    def test_strongest_signal_wins_a_single_slot(self):
        self.assertEqual(self.ranked_entry("spread"), ["BBB"])

    def test_first_symbol_wins_without_ranking(self):
        self.assertEqual(self.ranked_entry("none"), ["AAA"])

class RelativeStrengthTests(unittest.TestCase):
    def test_trailing_returns_use_the_lookback(self):
        bars = [{"ts": index, "close": 100.0 + index} for index in range(5)]
        returns = portfolio_sim.trailing_returns(bars, 2)
        self.assertEqual(sorted(returns), [2, 3, 4])
        self.assertAlmostEqual(returns[2], 102 / 100 - 1)

    def test_relative_strength_requires_outperformance(self):
        bars = [{"ts": i, "close": close} for i, close in enumerate([100.0, 100.5, 101.5])]
        frame = {"bars": bars}
        benchmark = {2: 0.01}
        self.assertTrue(portfolio_sim.relative_strength_ok(frame, 2, 2, benchmark))
        self.assertFalse(portfolio_sim.relative_strength_ok(frame, 2, 2, {2: 0.05}))
        self.assertFalse(portfolio_sim.relative_strength_ok(frame, 2, 2, {}))
        self.assertFalse(portfolio_sim.relative_strength_ok(frame, 1, 2, benchmark))

    def test_relative_strength_gate_filters_entries(self):
        closes = [100.0] * 30 + [100.0 + index for index in range(1, 21)]
        symbol = bars_from(closes)
        benchmark_up = bars_from([100.0 * (1.01 ** index) for index in range(len(closes))])
        benchmark_flat = bars_from([100.0] * len(closes))
        base = {**BASE, "min_spread_pct": 0.001, "min_buy_rsi": 0.0,
                "relative_strength_bars": 10, "intraday_allocation_pct": 0.02}
        weak_benchmark = simulate_portfolio(
            {"AAA": symbol}, base, benchmark_bars=benchmark_up)
        strong_benchmark = simulate_portfolio(
            {"AAA": symbol}, base, benchmark_bars=benchmark_flat)
        self.assertEqual(weak_benchmark["metrics"]["closed_trades"], 0)
        self.assertEqual(strong_benchmark["metrics"]["closed_trades"], 1)

class AtrThresholdTests(unittest.TestCase):
    def test_atr_percentage_uses_the_true_range(self):
        bars = [{"high": 101.0, "low": 99.0, "close": 100.0} for _ in range(5)]
        values = portfolio_sim.atr_percentages(bars, 3)
        self.assertIsNone(values[0])
        self.assertIsNone(values[1])
        self.assertAlmostEqual(values[2], 2.0 / 100.0)
        self.assertAlmostEqual(values[-1], 2.0 / 100.0)

    def test_atr_percentage_requires_a_period(self):
        bars = [{"high": 101.0, "low": 99.0, "close": 100.0}]
        self.assertEqual(portfolio_sim.atr_percentages(bars, 0), [None])

    def gated_trades(self, multiple):
        closes = [100.0] * 30 + [100.0 + 0.5 * index for index in range(1, 21)]
        # A 1% half-spread makes this name's ATR about 2% of price.
        bars = bars_from(closes, spread=0.01)
        config = {**BASE, "min_spread_pct": 0.0001, "min_buy_rsi": 0.0,
                  "atr_spread_multiple": multiple, "intraday_allocation_pct": 0.02}
        return simulate_portfolio({"AAA": bars}, config)["metrics"]["closed_trades"]

    def test_atr_multiple_filters_a_volatile_name(self):
        self.assertEqual(self.gated_trades(0.0), 1)
        self.assertEqual(self.gated_trades(2.0), 0)

class MeanReversionTests(unittest.TestCase):
    def test_rsi_series_tracks_direction(self):
        falling = portfolio_sim._rsi_series([100.0 - index for index in range(20)], 14)
        rising = portfolio_sim._rsi_series([100.0 + index for index in range(20)], 14)
        self.assertIsNone(falling[13])
        self.assertLess(falling[-1], 20.0)
        self.assertGreater(rising[-1], 80.0)

    def test_session_vwap_resets_each_day(self):
        day1 = datetime(2026, 11, 6, 14, 30, tzinfo=timezone.utc)
        day2 = datetime(2026, 11, 9, 14, 30, tzinfo=timezone.utc)
        bars = [
            {"ts": day1, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10},
            {"ts": day1 + timedelta(minutes=1), "high": 111.0, "low": 109.0,
             "close": 110.0, "volume": 10},
            {"ts": day2, "high": 201.0, "low": 199.0, "close": 200.0, "volume": 10},
        ]
        values = portfolio_sim._session_vwap(bars)
        self.assertAlmostEqual(values[0], 100.0)
        self.assertAlmostEqual(values[1], 105.0)
        self.assertAlmostEqual(values[2], 200.0)

    def reversion_result(self, closes):
        config = {**BASE, "premise": "mean_reversion", "mr_entry_rsi": 30.0,
                  "mr_deviation_pct": 0.005, "mr_target_pct": 0.005,
                  "mr_stop_pct": 0.02, "intraday_allocation_pct": 0.02}
        return simulate_portfolio({"AAA": bars_from(closes)}, config)

    def test_buys_a_stretched_dip_and_exits_on_the_reversion(self):
        closes = ([100.0] * 30 + [100.0 - 0.6 * index for index in range(1, 6)]
                  + [97.0 + 0.6 * index for index in range(1, 16)])
        result = self.reversion_result(closes)
        self.assertEqual(result["metrics"]["closed_trades"], 1)
        self.assertEqual(result["trades"][0]["exit_reason"], "take_profit")

    def test_does_not_buy_a_rising_market(self):
        closes = [100.0 + 0.5 * index for index in range(60)]
        self.assertEqual(self.reversion_result(closes)["metrics"]["closed_trades"], 0)

class PassiveEntryTests(unittest.TestCase):
    def bars(self, after):
        """30 flat bars then explicit bars: (open, high, low, close) tuples."""
        start = datetime(2026, 11, 6, 14, 30, tzinfo=timezone.utc)
        rows = [{"ts": start + timedelta(minutes=i), "open": 100.0, "high": 100.1,
                 "low": 99.9, "close": 100.0} for i in range(30)]
        for offset, (o, h, l, c) in enumerate(after, start=30):
            rows.append({"ts": start + timedelta(minutes=offset), "open": o,
                         "high": h, "low": l, "close": c})
        return rows

    def run_fill(self, entry_fill, after, timeout=5):
        config = {**BASE, "min_spread_pct": 0.0005, "min_buy_rsi": 0.0,
                  "intraday_allocation_pct": 0.02, "entry_fill": entry_fill,
                  "passive_timeout_bars": timeout}
        result = simulate_portfolio({"AAA": self.bars(after)}, config)
        return result["trades"]

    # Bar 30 is the crossover (close 100.4 = the passive limit); bar 31 dips
    # through it, then the series runs up to the 4% target.
    AFTER = [(100.0, 100.6, 100.0, 100.4), (100.6, 101.0, 100.0, 100.9),
             (102.0, 102.5, 101.8, 102.2), (103.5, 104.0, 103.2, 103.8),
             (105.0, 105.5, 104.8, 105.2)]

    def test_market_entry_fills_at_the_next_open(self):
        trades = self.run_fill("next_open", self.AFTER)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["entry_price"], 100.6)

    def test_passive_entry_fills_at_the_signal_close(self):
        trades = self.run_fill("passive_limit", self.AFTER)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades[0]["entry_price"], 100.4)
        self.assertEqual(trades[0]["exit_reason"], "take_profit")
        self.assertAlmostEqual(trades[0]["gross_return_pct"], 4.0, places=2)

    def test_passive_entry_is_dropped_after_the_timeout(self):
        never_dips = [(100.6, 101.0, 100.5, 100.9), (101.2, 101.6, 101.0, 101.4),
                      (101.8, 102.2, 101.6, 102.0), (102.4, 102.8, 102.2, 102.6)]
        self.assertEqual(self.run_fill("passive_limit", never_dips, timeout=2), [])

class AtrStopTests(unittest.TestCase):
    def test_flat_stop_is_used_when_the_multiple_is_off(self):
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 0.0, 0.0006), 0.02)
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 30.0, None), 0.02)

    def test_stop_scales_with_volatility_between_limits(self):
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 30.0, 0.0006), 0.018)
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 30.0, 0.0001), 0.003)
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 30.0, 0.005), 0.05)
        self.assertAlmostEqual(portfolio_sim.stop_percentage(0.02, 30.0, 0.00001), 0.002)

class PointInTimeUniverseGateTests(unittest.TestCase):
    def test_symbol_is_skipped_when_the_session_screen_excluded_it(self):
        bars = bars_from(breakout_path())
        config = {**BASE, "intraday_allocation_pct": 0.02}
        session = bars[0]["ts"].date()
        excluded = simulate_portfolio({"AAPL": bars}, config,
                                      universe_by_session={session: set()})
        included = simulate_portfolio({"AAPL": bars}, config,
                                      universe_by_session={session: {"AAPL"}})
        self.assertEqual(excluded["metrics"]["closed_trades"], 0)
        self.assertEqual(included["metrics"]["closed_trades"], 1)
