import unittest
from datetime import date
from unittest.mock import patch

from app.services import research_grid


def fake_result(oos_mean, n, ci_low, ci_high, pf=1.2,
                excess_above_zero=True, deflated_passes=True):
    return {
        "out_of_sample": {
            "significance": {
                "n": n, "mean": oos_mean, "ci_low": ci_low, "ci_high": ci_high,
                "ci_above_zero": ci_low is not None and ci_low > 0,
                "deflated": {"passes": deflated_passes, "trials": 2,
                             "probability": 0.99 if deflated_passes else 0.80},
            },
            "metrics": {"profit_factor": pf, "total_return_pct": 0.1,
                        "average_exposure_pct": 0.5},
            "benchmark_relative": {
                "mean_excess_pct": 0.05, "ci_low_pct": 0.01,
                "ci_high_pct": 0.1, "ci_above_zero": excess_above_zero,
            },
        },
        "in_sample": {"significance": {"n": 40}},
        "metrics": {"closed_trades": 50},
        "period": {"symbols": 1},
    }


BASE = {"starting_equity": 100_000.0, "cost_bps_per_side": 5.0,
        "split_fraction": 0.7}


class VariantTests(unittest.TestCase):
    def test_matrix_expands_every_dimension(self):
        variants = research_grid.build_variants(
            [0.001, 0.002], [55.0, 65.0], [(5, 20), (10, 40)], ["signal", "trailing"])
        self.assertEqual(len(variants), 2 * 2 * 2 * 2)
        self.assertEqual(variants[0]["fast_bars"], 5)
        self.assertEqual(variants[-1]["exit_style"], "trailing")

    def test_premises_expand_the_matrix(self):
        variants = research_grid.build_variants(
            [0.001], [55.0], [(5, 20)], ["signal"],
            ["sma_crossover", "opening_range_breakout", "gap_up"])
        self.assertEqual(len(variants), 3)
        self.assertEqual([item["premise"] for item in variants],
                         ["sma_crossover", "opening_range_breakout", "gap_up"])

    def test_regime_smas_expand_the_matrix_and_label(self):
        variants = research_grid.build_variants(
            [0.001], [65.0], [(5, 20)], ["signal"],
            ["sma_crossover"], None, [0, 100])
        self.assertEqual(len(variants), 2)
        self.assertFalse(variants[0]["regime_filter_enabled"])
        self.assertTrue(variants[1]["regime_filter_enabled"])
        self.assertEqual(variants[1]["regime_sma"], 100)
        self.assertTrue(research_grid.variant_label(variants[1]).endswith("reg100"))
        self.assertNotIn("reg", research_grid.variant_label(variants[0]))

    def test_hold_confirmation_and_resample_expand_and_label(self):
        variants = research_grid.build_variants(
            [0.001], [65.0], [(5, 20)], ["signal"], ["sma_crossover"], None, None,
            [15.0], [0.0015], [5])
        self.assertEqual(len(variants), 1)
        variant = variants[0]
        self.assertEqual(variant["min_hold_minutes"], 15.0)
        self.assertEqual(variant["exit_confirmation_spread_pct"], 0.0015)
        self.assertEqual(variant["resample_minutes"], 5)
        label = research_grid.variant_label(variant)
        self.assertIn("hold15", label)
        self.assertIn("conf0.0015", label)
        self.assertIn("rs5", label)

    def test_label_carries_the_premise(self):
        label = research_grid.variant_label({
            "fast_bars": 5, "slow_bars": 20, "min_spread_pct": 0.001,
            "min_buy_rsi": 55.0, "exit_style": "signal",
            "premise": "opening_range_breakout",
        })
        self.assertTrue(label.startswith("opening_range_breakout|"))

    def test_label_carries_the_distinguishing_parameters(self):
        label = research_grid.variant_label({
            "fast_bars": 5, "slow_bars": 20, "min_spread_pct": 0.0015,
            "min_buy_rsi": 65.0, "exit_style": "protective_only",
        })
        self.assertIn("5/20", label)
        self.assertIn("s0.0015", label)
        self.assertIn("r65", label)
        self.assertIn("protective_only", label)


class RunGridTests(unittest.TestCase):
    def variants(self):
        return [
            {"min_spread_pct": 0.001, "min_buy_rsi": 55.0,
             "fast_bars": 5, "slow_bars": 20, "exit_style": "signal"},
            {"min_spread_pct": 0.002, "min_buy_rsi": 65.0,
             "fast_bars": 5, "slow_bars": 20, "exit_style": "signal"},
        ]

    def fake_by_spread(self, _bars, config, **_):
        if config["min_spread_pct"] == 0.001:
            return fake_result(0.20, 40, 0.05, 0.40)
        return fake_result(-0.10, 60, -0.30, 0.10)

    def test_rows_are_ranked_by_out_of_sample_gross(self):
        with patch.object(research_grid, "simulate_portfolio",
                          side_effect=self.fake_by_spread):
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants(), min_oos_trades=30)

        self.assertEqual(rows[0]["variant"]["min_spread_pct"], 0.001)
        self.assertAlmostEqual(rows[0]["oos_gross_pct"], 0.30)
        self.assertAlmostEqual(rows[1]["oos_gross_pct"], 0.00)
        self.assertTrue(rows[0]["validated"])
        self.assertFalse(rows[1]["validated"])

    def test_deflated_significance_blocks_a_grid_winner(self):
        with patch.object(research_grid, "simulate_portfolio",
                          return_value=fake_result(0.20, 40, 0.05, 0.40,
                                                   deflated_passes=False)):
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants(), min_oos_trades=30)

        self.assertFalse(rows[0]["validated"])

    def test_minimum_oos_trade_count_blocks_promotion(self):
        with patch.object(research_grid, "simulate_portfolio",
                          return_value=fake_result(0.20, 10, 0.05, 0.40)):
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants()[:1], min_oos_trades=30)

        self.assertFalse(rows[0]["validated"])

    def test_absolute_mandate_promotes_on_the_trade_edge_alone(self):
        fake = fake_result(0.25, 60, 0.10, 0.40, excess_above_zero=False)
        with patch.object(research_grid, "simulate_portfolio", return_value=fake):
            absolute = research_grid.run_grid(
                {"AAPL": []}, {}, {**BASE, "mandate": "absolute"},
                self.variants()[:1], min_oos_trades=30)
            relative = research_grid.run_grid(
                {"AAPL": []}, {}, {**BASE, "mandate": "relative"},
                self.variants()[:1], min_oos_trades=30)

        self.assertTrue(absolute[0]["validated"])
        self.assertFalse(relative[0]["validated"])

    def test_missing_benchmark_edge_blocks_promotion(self):
        with patch.object(research_grid, "simulate_portfolio",
                          return_value=fake_result(0.25, 60, 0.10, 0.40,
                                                   excess_above_zero=False)):
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants()[:1], min_oos_trades=30)

        self.assertTrue(rows[0]["oos_ci_low"] > 0)
        self.assertFalse(rows[0]["validated"])

    def test_spread_that_spans_zero_is_not_promoted(self):
        with patch.object(research_grid, "simulate_portfolio",
                          return_value=fake_result(0.05, 100, -0.02, 0.12)):
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants()[:1], min_oos_trades=30)

        self.assertFalse(rows[0]["validated"])

    def test_persist_records_the_out_of_sample_verdict(self):
        with patch.object(research_grid, "simulate_portfolio",
                          side_effect=self.fake_by_spread), \
                patch.object(research_grid, "save_strategy_validation") as save:
            rows = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants()[:1],
                persist=True, min_oos_trades=30)

        save.assert_called_once()
        args = save.call_args.args
        self.assertEqual(args[3], 40)
        self.assertAlmostEqual(args[4], 0.20)
        self.assertTrue(args[7])
        self.assertIn("config_hash", rows[0])
        report = args[8]
        self.assertEqual(report["basis"], "out_of_sample")
        self.assertIn("in_sample", report)
        self.assertIn("out_of_sample", report)

    def test_without_persist_nothing_is_written(self):
        with patch.object(research_grid, "simulate_portfolio",
                          side_effect=self.fake_by_spread), \
                patch.object(research_grid, "save_strategy_validation") as save:
            research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants()[:1], min_oos_trades=30)

        save.assert_not_called()


DAILY_BASE = {
    "starting_equity": 100_000.0,
    "swing_allocation_pct": 0.30, "core_allocation_pct": 0.50,
    "swing_sma": 20, "swing_atr_period": 14, "swing_atr_multiple": 2.0,
    "core_fast": 50, "core_slow": 200, "core_stop_loss_pct": 0.20,
    "cost_bps_per_side": 5.0, "split_fraction": 0.7,
}


class DailyGridTests(unittest.TestCase):
    def test_variants_include_a_baseline_and_each_regime(self):
        variants = research_grid.build_daily_variants([50, 200])
        self.assertEqual([item["label"] for item in variants],
                         ["no-regime", "regime50", "regime200"])
        self.assertFalse(variants[0]["regime_filter_enabled"])
        self.assertTrue(variants[1]["regime_filter_enabled"])

    def test_daily_grid_ranks_and_persists_out_of_sample_verdicts(self):
        with patch.object(research_grid, "simulate_daily_portfolio",
                          return_value=fake_result(0.5, 40, 0.2, 0.9)), \
                patch.object(research_grid, "save_strategy_validation") as save:
            rows = research_grid.run_daily_grid(
                {"AAPL": []}, [], {}, DAILY_BASE,
                research_grid.build_daily_variants([200]),
                persist=True, min_oos_trades=30)

        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["validated"] for row in rows))
        self.assertEqual(save.call_count, 2)
        args = save.call_args.args
        self.assertEqual(args[1], "daily-swing-core-v1")
        self.assertAlmostEqual(args[4], 0.5)


if __name__ == "__main__":
    unittest.main()

class PointInTimeUniverseTests(unittest.TestCase):
    def rows(self, volume):
        return [{"time": f"2026-11-{day:02d}", "close": 100.0, "volume": volume}
                for day in range(1, 21)]

    def test_screen_is_evaluated_per_session(self):
        from app.settings import Settings
        settings = Settings(_env_file=None)
        with patch("app.database.recent_daily_bars",
                   side_effect=lambda symbol, _days: self.rows(
                       2_000_000 if symbol == "AAPL" else 1_000)):
            allowed = research_grid.point_in_time_universe(["AAPL", "TINY"], 700, settings)

        self.assertEqual(allowed[date(2026, 11, 20)], {"AAPL"})
        self.assertNotIn("TINY", allowed[date(2026, 11, 20)])
        self.assertNotIn(date(2026, 11, 19), allowed)

    def test_short_history_is_skipped(self):
        from app.settings import Settings
        with patch("app.database.recent_daily_bars",
                   return_value=self.rows(2_000_000)[:10]):
            allowed = research_grid.point_in_time_universe(
                ["AAPL"], 700, Settings(_env_file=None))
        self.assertEqual(allowed, {})

class LiveEquivalenceTests(unittest.TestCase):
    def base(self, **overrides):
        return {"premise": "sma_crossover", "exit_style": "signal",
                "entry_fill": "next_open", "signal_ranking": "none",
                "relative_strength_bars": 0, "atr_spread_multiple": 0.0,
                "stop_atr_multiple": 0.0, "min_hold_minutes": 0.0,
                "exit_confirmation_spread_pct": 0.0, "resample_minutes": 1,
                **overrides}

    def test_the_live_configuration_is_live_equivalent(self):
        self.assertTrue(research_grid.live_equivalent(self.base()))

    def test_simulator_only_choices_fail_the_check(self):
        for override in ({"premise": "gap_up"}, {"exit_style": "protective_only"},
                         {"entry_fill": "passive_limit"}, {"signal_ranking": "spread"},
                         {"relative_strength_bars": 30}, {"atr_spread_multiple": 2.0},
                         {"stop_atr_multiple": 20.0}, {"min_hold_minutes": 15.0},
                         {"exit_confirmation_spread_pct": 0.0015},
                         {"resample_minutes": 5}):
            with self.subTest(override=override):
                self.assertFalse(research_grid.live_equivalent(self.base(**override)))

    def test_regime_is_live_only_for_the_daily_path(self):
        config = self.base(regime_filter_enabled=True)
        self.assertFalse(research_grid.live_equivalent(config))
        self.assertTrue(research_grid.live_equivalent(config, allow_regime=True))


class CostCalibrationTests(unittest.TestCase):
    def test_per_side_cost_is_quantity_weighted(self):
        trades = [
            {"quantity": 10.0, "entry_adverse_slippage_bps": 4.0,
             "exit_adverse_slippage_bps": 2.0},
            {"quantity": 30.0, "entry_adverse_slippage_bps": 8.0,
             "exit_adverse_slippage_bps": 6.0},
        ]
        with patch("app.database.managed_fills", return_value=[]), \
                patch("app.trade_accounting.build_realized_trade_report",
                      return_value={"trades": trades}):
            calibration = research_grid.realized_cost_bps()
        self.assertAlmostEqual(calibration["entry_bps"], 7.0)
        self.assertAlmostEqual(calibration["exit_bps"], 5.0)
        self.assertAlmostEqual(calibration["per_side_bps"], 6.0)
        self.assertEqual(calibration["trades"], 2)

    def test_missing_slippage_returns_nothing(self):
        with patch("app.database.managed_fills", return_value=[]), \
                patch("app.trade_accounting.build_realized_trade_report",
                      return_value={"trades": [{"quantity": 1.0}]}):
            self.assertIsNone(research_grid.realized_cost_bps())

class MultiSplitTests(unittest.TestCase):
    variants = [
        {"min_spread_pct": 0.001, "min_buy_rsi": 55.0,
         "fast_bars": 5, "slow_bars": 20, "exit_style": "signal"},
    ]

    def run_splits(self, results):
        def fake(_bars, config, **_):
            return results[config["split_fraction"]]
        with patch.object(research_grid, "simulate_portfolio", side_effect=fake):
            return research_grid.run_grid(
                {"AAPL": []}, {}, BASE, self.variants, min_oos_trades=30,
                splits=[0.5, 0.8])

    def test_variant_is_stable_only_when_every_split_passes(self):
        rows = self.run_splits({
            0.5: fake_result(0.20, 40, 0.05, 0.40),
            0.8: fake_result(-0.10, 40, -0.30, 0.10),
        })
        row = rows[0]
        self.assertFalse(row["stable"])
        self.assertFalse(row["validated"])
        self.assertEqual(len(row["splits"]), 2)
        self.assertEqual(row["worst_split"], 0.8)
        self.assertAlmostEqual(row["oos_net_pct"], -0.10)
        self.assertEqual([item["passed"] for item in row["splits"]], [True, False])

    def test_all_splits_passing_is_stable(self):
        rows = self.run_splits({
            0.5: fake_result(0.20, 40, 0.05, 0.40),
            0.8: fake_result(0.10, 40, 0.02, 0.30),
        })
        self.assertTrue(rows[0]["stable"])
        self.assertTrue(rows[0]["validated"])
        self.assertEqual(rows[0]["worst_split"], 0.8)


class UniverseSourceTests(unittest.TestCase):
    def test_database_source_uses_stored_symbols(self):
        with patch("app.database.stored_symbols", return_value=["AAPL", "MSFT"]):
            symbols = research_grid.resolve_symbols(None, 10, "database")
        self.assertEqual(symbols, ["AAPL", "MSFT"])

    def test_empty_database_raises(self):
        with patch("app.database.stored_symbols", return_value=[]):
            with self.assertRaises(ValueError):
                research_grid.resolve_symbols(None, 10, "database")

class HoldoutTests(unittest.TestCase):
    def bars(self):
        from datetime import date, datetime, timezone
        rows = []
        for day in (date(2024, 3, 1), date(2024, 6, 3), date(2025, 3, 3)):
            rows.append({"ts": datetime(day.year, day.month, day.day, 14, 30,
                                        tzinfo=timezone.utc), "open": 100.0,
                         "high": 101.0, "low": 99.0, "close": 100.0})
        return {"AAPL": rows}

    def test_window_separates_inside_and_outside(self):
        from datetime import date
        outside, inside = research_grid.split_by_window(
            self.bars(), date(2024, 1, 1), date(2025, 1, 1))
        self.assertEqual(len(outside["AAPL"]), 1)
        self.assertEqual(len(inside["AAPL"]), 2)

    def test_failed_holdout_blocks_promotion(self):
        variants = [{"min_spread_pct": 0.001, "min_buy_rsi": 55.0,
                     "fast_bars": 5, "slow_bars": 20, "exit_style": "signal"}]
        with patch.object(research_grid, "simulate_portfolio",
                          return_value=fake_result(0.20, 40, 0.05, 0.40)):
            blocked = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, variants, min_oos_trades=30,
                holdout_ok={research_grid.variant_label(variants[0]): False})
            allowed = research_grid.run_grid(
                {"AAPL": []}, {}, BASE, variants, min_oos_trades=30,
                holdout_ok={research_grid.variant_label(variants[0]): True})
        self.assertFalse(blocked[0]["validated"])
        self.assertFalse(blocked[0]["holdout_passed"])
        self.assertTrue(allowed[0]["validated"])
