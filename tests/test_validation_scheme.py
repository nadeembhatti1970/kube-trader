import unittest
from unittest.mock import MagicMock, patch

from app import database
from app.validation import (
    VALIDATION_SCHEME_VERSION,
    config_key,
    deflated_sharpe,
    significance_summary,
    validation_config_key,
    validation_verdict,
)


class ValidationKeyTests(unittest.TestCase):
    def test_scheme_version_is_part_of_the_key(self):
        current = validation_config_key({"strategy": "x", "signal_fast_bars": 5})
        previous = validation_config_key({"strategy": "x", "signal_fast_bars": 5},
                                         scheme_version=1)
        self.assertNotEqual(current["key"], previous["key"])
        self.assertEqual(current["scheme_version"], VALIDATION_SCHEME_VERSION)
        self.assertEqual(previous["scheme_version"], 1)

    def test_namespaces_do_not_collide(self):
        params = {"stop_loss_pct": 0.02}
        intraday = config_key("intraday", params)
        daily = config_key("daily-swing-core", params)
        self.assertNotEqual(intraday["key"], daily["key"])
        self.assertEqual(daily["namespace"], "daily-swing-core")

    def test_key_is_stable_for_the_same_inputs(self):
        first = config_key("intraday", {"a": 1, "b": 2})
        second = config_key("intraday", {"b": 2, "a": 1})
        self.assertEqual(first["key"], second["key"])


class DeflatedSignificanceTests(unittest.TestCase):
    def values(self):
        return [0.5] * 25 + [-0.1] * 25

    def test_more_trials_lower_the_probability(self):
        one = deflated_sharpe(self.values(), trials=1)
        hundred = deflated_sharpe(self.values(), trials=100)
        many = deflated_sharpe(self.values(), trials=10_000)
        self.assertGreater(one["probability"], hundred["probability"])
        self.assertGreater(hundred["probability"], many["probability"])
        self.assertAlmostEqual(one["null_sharpe"], 0.0)
        self.assertGreater(hundred["null_sharpe"], 0.0)

    def test_a_grid_winner_can_fail_on_the_deflated_test(self):
        self.assertTrue(deflated_sharpe(self.values(), trials=1)["passes"])
        self.assertFalse(deflated_sharpe(self.values(), trials=10_000)["passes"])

    def test_degenerate_samples_return_nothing(self):
        self.assertIsNone(deflated_sharpe([1.0, 2.0]))
        self.assertIsNone(deflated_sharpe([1.0] * 10))

    def test_verdict_requires_deflation_for_a_grid(self):
        summary = significance_summary(self.values(), trials=10_000)
        self.assertFalse(
            validation_verdict(summary, min_trades=10, mandate="absolute",
                               trials=10_000))
        loose = significance_summary(self.values(), trials=1)
        self.assertTrue(
            validation_verdict(loose, min_trades=10, mandate="absolute", trials=1))


class ValidationStorageTests(unittest.TestCase):
    def test_save_records_the_scheme_version(self):
        db = MagicMock()
        with patch.object(database, "connect") as connect:
            connect.return_value.__enter__.return_value = db
            database.save_strategy_validation(
                "hash", "strategy", {"a": 1}, 40, 0.2, 0.05, 0.4, True, {},
                scheme_version=2)

        params = db.execute.call_args.args[1]
        self.assertEqual(params[-1], 2)

    def test_purge_removes_only_older_schemes(self):
        db = MagicMock()
        db.execute.return_value.rowcount = 12
        with patch.object(database, "connect") as connect:
            connect.return_value.__enter__.return_value = db
            deleted = database.purge_strategy_validation_before_scheme(3)

        self.assertEqual(deleted, 12)
        self.assertEqual(db.execute.call_args.args[1], (3,))

    def test_latest_filters_on_the_current_scheme(self):
        db = MagicMock()
        db.execute.return_value.fetchone.return_value = {"validated": True}
        with patch.object(database, "connect") as connect:
            connect.return_value.__enter__.return_value = db
            record = database.latest_strategy_validation("hash")

        self.assertTrue(record["validated"])
        params = db.execute.call_args.args[1]
        self.assertEqual(params, ("hash", VALIDATION_SCHEME_VERSION))


if __name__ == "__main__":
    unittest.main()
