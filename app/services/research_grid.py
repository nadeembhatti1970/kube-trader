"""Rank intraday strategy variants on out-of-sample portfolio results.

Loads stored bars once, runs the matrix in-process, and promotes a variant only
when its out-of-sample bootstrap interval for the mean net trade return lies
entirely above zero and it meets the minimum trade count. Reads PostgreSQL and,
with --persist, writes validation records; it never publishes to Redis and never
places orders.

Usage:
    python -m app.services.research_grid
    python -m app.services.research_grid --spreads 0.001,0.0015 --rsis 55,65
    python -m app.services.research_grid --fast-slows 5:20,10:40 --persist
"""
import argparse
import itertools
import logging
from datetime import date

from app.database import (init_db, latest_account_snapshot, latest_universe_snapshot,
                          recent_bars, recent_daily_bars, save_strategy_validation)
from app.portfolio_daily_sim import (daily_config, daily_validation_params,
                                     simulate_daily_portfolio)
from app.portfolio_sim import simulate_portfolio
from app.settings import get_settings, strategy_config
from app.universe import sector_for_symbol
from app.validation import config_key, validation_config_key, validation_verdict

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("research-grid")
settings = get_settings()


def _floats(value: str) -> list[float]:
    return [float(item.strip()) for item in value.split(",") if item.strip()]


def _ints(value: str) -> list[int]:
    return [int(item.strip()) for item in value.split(",") if item.strip()]


def _fast_slows(value: str) -> list[tuple[int, int]]:
    pairs = []
    for item in value.split(","):
        if not item.strip():
            continue
        fast, slow = item.split(":")
        pairs.append((int(fast), int(slow)))
    return pairs


def build_variants(spreads: list[float], rsis: list[float],
                   fast_slows: list[tuple[int, int]],
                   exit_styles: list[str],
                   premises: list[str] | None = None,
                   entry_cutoffs: list[int] | None = None,
                   regime_smas: list[int] | None = None,
                   min_holds: list[float] | None = None,
                   exit_confirmation_spreads: list[float] | None = None,
                   resamples: list[int] | None = None,
                   rankings: list[str] | None = None,
                   relative_strength_bars: list[int] | None = None,
                   atr_multiples: list[float] | None = None,
                   mr_entry_rsis: list[float] | None = None,
                   mr_deviations: list[float] | None = None,
                   entry_fills: list[str] | None = None,
                   passive_offsets: list[float] | None = None,
                   stop_atr_multiples: list[float] | None = None) -> list[dict]:
    """Expand every dimension; a None dimension contributes a single default."""
    variants = []
    grid = itertools.product(
        premises or ["sma_crossover"], spreads, rsis, fast_slows, exit_styles,
        entry_cutoffs or [None], regime_smas or [None], min_holds or [None],
        exit_confirmation_spreads or [None], resamples or [None],
        rankings or [None], relative_strength_bars or [None], atr_multiples or [None],
        mr_entry_rsis or [None], mr_deviations or [None],
        entry_fills or [None], passive_offsets or [None],
        stop_atr_multiples or [None],
    )
    for (premise, spread, rsi, (fast, slow), style, cutoff, regime_sma, hold,
         confirm, resample, ranking, rs_back, atr_multiple, mr_rsi,
         mr_deviation, entry_fill, passive_offset, stop_multiple) in grid:
        variant = {
            "min_spread_pct": spread,
            "min_buy_rsi": rsi,
            "fast_bars": fast,
            "slow_bars": slow,
            "exit_style": style,
            "premise": premise,
        }
        if cutoff is not None:
            variant["intraday_entry_cutoff_minutes"] = cutoff
        if regime_sma is not None:
            variant["regime_filter_enabled"] = regime_sma > 0
            variant["regime_sma"] = max(regime_sma, 1)
        if hold is not None:
            variant["min_hold_minutes"] = hold
        if confirm is not None:
            variant["exit_confirmation_spread_pct"] = confirm
        if resample is not None:
            variant["resample_minutes"] = resample
        if ranking is not None:
            variant["signal_ranking"] = ranking
        if rs_back is not None:
            variant["relative_strength_bars"] = rs_back
        if atr_multiple is not None:
            variant["atr_spread_multiple"] = atr_multiple
        if mr_rsi is not None:
            variant["mr_entry_rsi"] = mr_rsi
        if mr_deviation is not None:
            variant["mr_deviation_pct"] = mr_deviation
        if entry_fill is not None:
            variant["entry_fill"] = entry_fill
        if passive_offset is not None:
            variant["passive_offset_pct"] = passive_offset
        if stop_multiple is not None:
            variant["stop_atr_multiple"] = stop_multiple
        variants.append(variant)
    return variants


# Choices the live signal and execution paths implement. Anything else is a
# simulator experiment and cannot be promoted to a live setting.
LIVE_EQUIVALENT_DEFAULTS = {
    "premise": "sma_crossover",
    "exit_style": "signal",
    "entry_fill": "next_open",
    "signal_ranking": "none",
    "relative_strength_bars": 0,
    "atr_spread_multiple": 0.0,
    "stop_atr_multiple": 0.0,
    "min_hold_minutes": 0.0,
    "exit_confirmation_spread_pct": 0.0,
    "resample_minutes": 1,
}


def live_equivalent(config: dict, allow_regime: bool = False) -> bool:
    """Report whether live code implements every choice this variant tested.

    The intraday workers do not apply the regime filter, ranking, relative strength,
    ATR thresholds or stops, passive fills, alternative premises, or the simulator's
    hold and exit-confirmation gates, so a verdict on those settings describes the
    simulator, not the bot.
    """
    for key, expected in LIVE_EQUIVALENT_DEFAULTS.items():
        value = config.get(key, expected)
        if isinstance(expected, float):
            if abs(float(value) - expected) > 1e-12:
                return False
        elif value != expected:
            return False
    if not allow_regime and config.get("regime_filter_enabled"):
        return False
    return True


def variant_label(variant: dict) -> str:
    suffix = "" if variant["exit_style"] == "signal" else f"|{variant['exit_style']}"
    premise = variant.get("premise", "sma_crossover")
    prefix = "" if premise == "sma_crossover" else f"{premise}|"
    cutoff = variant.get("intraday_entry_cutoff_minutes")
    cutoff_note = f" cut{cutoff}" if cutoff is not None else ""
    regime_note = ""
    if variant.get("regime_filter_enabled"):
        regime_note = f" reg{variant.get('regime_sma')}"
    extra = ""
    if variant.get("min_hold_minutes"):
        extra += f" hold{variant['min_hold_minutes']:g}"
    if variant.get("exit_confirmation_spread_pct"):
        extra += f" conf{variant['exit_confirmation_spread_pct']:g}"
    if int(variant.get("resample_minutes") or 1) > 1:
        extra += f" rs{variant['resample_minutes']}"
    if variant.get("signal_ranking") not in (None, "none"):
        extra += f" rank{variant['signal_ranking']}"
    if int(variant.get("relative_strength_bars") or 0) > 0:
        extra += f" rsb{variant['relative_strength_bars']}"
    if float(variant.get("atr_spread_multiple") or 0) > 0:
        extra += f" atr{variant['atr_spread_multiple']:g}"
    if variant.get("mr_entry_rsi") is not None:
        extra += f" mr{variant['mr_entry_rsi']:g}"
    if variant.get("mr_deviation_pct") is not None:
        extra += f" dev{variant['mr_deviation_pct']:g}"
    if variant.get("entry_fill") == "passive_limit":
        extra += f" pas{variant.get('passive_offset_pct', 0.0):g}"
    if float(variant.get("stop_atr_multiple") or 0) > 0:
        extra += f" stop{variant['stop_atr_multiple']:g}"
    return (f"{prefix}{variant['fast_bars']}/{variant['slow_bars']} "
            f"s{variant['min_spread_pct']:g} r{variant['min_buy_rsi']:g}{suffix}"
            f"{cutoff_note}{regime_note}{extra}")


def _candidate_config(config: dict) -> dict:
    candidate = strategy_config(settings)
    candidate.update({
        "signal_fast_bars": config["fast_bars"],
        "signal_slow_bars": config["slow_bars"],
        "signal_min_spread_pct": config["min_spread_pct"],
        "signal_min_buy_rsi": config["min_buy_rsi"],
        "exit_style": config["exit_style"],
        "trailing_stop_pct": config.get("trailing_stop_pct", 0.0),
        "min_hold_minutes": config.get("min_hold_minutes", 0.0),
        "exit_confirmation_spread_pct": config.get("exit_confirmation_spread_pct", 0.0),
        "resample_minutes": config.get("resample_minutes", 1),
        "split_fraction": config.get("split_fraction", 0.7),
        "premise": config.get("premise", "sma_crossover"),
        "opening_range_minutes": config.get("opening_range_minutes", 15),
        "gap_up_pct": config.get("gap_up_pct", 0.005),
        "mandate": config.get("mandate", "relative"),
        "backtest_cost_bps": config["cost_bps_per_side"],
        "intraday_entry_cutoff_minutes": config.get("intraday_entry_cutoff_minutes"),
        "intraday_entry_start_minutes": config.get("intraday_entry_start_minutes"),
        "intraday_flatten_minutes": config.get("intraday_flatten_minutes"),
        "regime_filter_enabled": config.get("regime_filter_enabled", False),
        "regime_sma": config.get("regime_sma", 200),
        "signal_ranking": config.get("signal_ranking", "none"),
        "relative_strength_bars": config.get("relative_strength_bars", 0),
        "atr_spread_multiple": config.get("atr_spread_multiple", 0.0),
        "atr_spread_period": config.get("atr_spread_period", 30),
        "mr_entry_rsi": config.get("mr_entry_rsi", 30.0),
        "mr_deviation_pct": config.get("mr_deviation_pct", 0.005),
        "mr_stop_pct": config.get("mr_stop_pct", 0.0075),
        "mr_target_pct": config.get("mr_target_pct", 0.005),
        "entry_fill": config.get("entry_fill", "next_open"),
        "passive_offset_pct": config.get("passive_offset_pct", 0.0),
        "stop_atr_multiple": config.get("stop_atr_multiple", 0.0),
    })
    return candidate


def run_grid(bars_by_symbol: dict[str, list[dict]], sectors: dict[str, str],
             base_config: dict, variants: list[dict], *,
             persist: bool = False, min_oos_trades: int = 30,
             confidence: float = 0.95,
             regime_bars: list[dict] | None = None,
             benchmark_bars: list[dict] | None = None,
             universe_by_session: dict | None = None,
             splits: list[float] | None = None,
             holdout_ok: dict[str, bool] | None = None) -> list[dict]:
    """Evaluate variants across one or more chronological splits.

    With several splits a variant is stable only when every split's verdict passes;
    the headline figures come from the worst split, so ranking never rewards the
    single best period.
    """
    fractions = [float(item) for item in
                 (splits or [base_config.get("split_fraction", 0.7)])]
    cost = 2.0 * float(base_config["cost_bps_per_side"]) / 100.0
    rows = []
    for variant in variants:
        base_variant = {**base_config, **variant}
        equivalent = live_equivalent(base_variant)
        per_split = []
        for fraction in fractions:
            config = {**base_variant, "split_fraction": fraction}
            result = simulate_portfolio(
                bars_by_symbol, config, sectors=sectors,
                validation={"confidence": confidence, "trials": len(variants)},
                regime_bars=regime_bars if config.get("regime_filter_enabled") else None,
                benchmark_bars=benchmark_bars
                if int(config.get("relative_strength_bars") or 0) > 0 else None,
                universe_by_session=universe_by_session)
            out_of_sample = result.get("out_of_sample") or {}
            significance = out_of_sample.get("significance") or {}
            metrics = out_of_sample.get("metrics") or {}
            benchmark_relative = out_of_sample.get("benchmark_relative") or {}
            mean = significance.get("mean")
            verdict = validation_verdict(
                significance, min_oos_trades, benchmark_relative,
                mandate=config.get("mandate", "relative"), trials=len(variants))
            per_split.append({
                "split": fraction, "config": config, "result": result,
                "significance": significance, "metrics": metrics,
                "benchmark": benchmark_relative, "mean": mean,
                "verdict": bool(verdict),
                "is_trades": ((result.get("in_sample") or {}).get("significance")
                              or {}).get("n", 0),
            })
        worst = min(per_split,
                    key=lambda item: (item["mean"] is None, item["mean"] or 0.0))
        significance = worst["significance"]
        metrics = worst["metrics"]
        benchmark_relative = worst["benchmark"]
        mean = significance.get("mean")
        gross = mean + cost if mean is not None else None
        stable = all(item["verdict"] for item in per_split)
        holdout_passed = holdout_ok.get(variant_label(variant)) if holdout_ok else None
        if persist and equivalent:
            # A stored verdict only claims validated when every split passed.
            for item in per_split:
                candidate = _candidate_config(item["config"])
                identity = validation_config_key(candidate)
                split_significance = item["significance"]
                save_strategy_validation(
                    identity["key"], candidate.get("strategy", "unknown"),
                    identity["config"], int(split_significance.get("n") or 0),
                    split_significance.get("mean"),
                    split_significance.get("ci_low"),
                    split_significance.get("ci_high"),
                    bool(item["verdict"] and stable and holdout_passed is not False),
                    {
                        "basis": "out_of_sample",
                        "config": item["config"],
                        "split_fraction": item["split"],
                        "stable": stable,
                        "splits": [entry["split"] for entry in per_split],
                        "in_sample": item["result"].get("in_sample"),
                        "out_of_sample": item["result"].get("out_of_sample"),
                        "benchmark_relative_out_of_sample": item["benchmark"],
                        "metrics": item["result"].get("metrics"),
                        "period": item["result"].get("period"),
                    },
                    scheme_version=identity["scheme_version"],
                )
                item["config_hash"] = identity["key"]
        elif persist:
            log.warning("%s is a simulator-only configuration; not persisted",
                        variant_label(variant))
        rows.append({
            "variant": variant,
            "label": variant_label(variant),
            "is_trades": worst["is_trades"],
            "oos_trades": significance.get("n", 0),
            "oos_gross_pct": gross,
            "oos_net_pct": mean,
            "oos_ci_low": significance.get("ci_low"),
            "oos_ci_high": significance.get("ci_high"),
            "oos_pf": metrics.get("profit_factor"),
            "oos_return_pct": metrics.get("total_return_pct"),
            "oos_exposure_pct": metrics.get("average_exposure_pct"),
            "oos_excess_pct": benchmark_relative.get("mean_excess_pct"),
            "oos_excess_ci_low": benchmark_relative.get("ci_low_pct"),
            "oos_excess_ci_high": benchmark_relative.get("ci_high_pct"),
            "oos_drawdown_pct": metrics.get("max_drawdown_pct"),
            "oos_turnover": metrics.get("turnover_ratio"),
            "oos_cost_drag_pct": metrics.get("cost_drag_pct"),
            "splits": [
                {"split": item["split"],
                 "oos_trades": item["significance"].get("n", 0),
                 "net_pct": item["mean"],
                 "ci_low": item["significance"].get("ci_low"),
                 "ci_high": item["significance"].get("ci_high"),
                 "passed": item["verdict"]}
                for item in per_split
            ],
            "worst_split": worst["split"],
            "config_hash": worst.get("config_hash"),
            "stable": stable,
            "holdout_passed": holdout_passed,
            "live_equivalent": equivalent,
            "validated": stable and equivalent and holdout_passed is not False,
        })
    rows.sort(key=lambda item: (
        item["oos_gross_pct"] is None, -(item["oos_gross_pct"] or 0.0)))
    return rows


def realized_cost_bps() -> dict | None:
    """Per-side cost implied by adverse slippage actually recorded on closed trades."""
    from app.database import managed_fills
    from app.trade_accounting import build_realized_trade_report

    trades = build_realized_trade_report(managed_fills())["trades"]
    rows = [trade for trade in trades
            if trade.get("entry_adverse_slippage_bps") is not None
            and trade.get("exit_adverse_slippage_bps") is not None
            and (trade.get("quantity") or 0) > 0]
    if not rows:
        return None
    quantity = sum(trade["quantity"] for trade in rows)
    entry = sum(trade["entry_adverse_slippage_bps"] * trade["quantity"]
                for trade in rows) / quantity
    exit_side = sum(trade["exit_adverse_slippage_bps"] * trade["quantity"]
                    for trade in rows) / quantity
    return {"entry_bps": entry, "exit_bps": exit_side,
            "per_side_bps": (entry + exit_side) / 2.0, "trades": len(rows)}


def split_by_window(bars_by_symbol: dict, start, end):
    """Separate bars into (outside, inside) a holdout window."""
    def stamp(bar):
        value = bar.get("ts") or bar.get("day") or bar.get("time")
        if isinstance(value, str):
            return date.fromisoformat(value[:10])
        return value.date() if hasattr(value, "date") else value

    outside, inside = {}, {}
    for symbol, bars in bars_by_symbol.items():
        outside_rows, inside_rows = [], []
        for bar in bars:
            if start <= stamp(bar) < end:
                inside_rows.append(bar)
            else:
                outside_rows.append(bar)
        if outside_rows:
            outside[symbol] = outside_rows
        if inside_rows:
            inside[symbol] = inside_rows
    return outside, inside


def point_in_time_universe(symbols: list[str], days: int, settings) -> dict:
    """Symbols that would have passed the price and dollar-volume screen each day.

    Removes the liquidity part of the selection bias: a name is only tradable on a
    session if its own trailing 20-session dollar volume and price cleared the live
    thresholds then. The weight-ranking bias of today's holdings is not addressed.
    """
    from app.database import recent_daily_bars

    allowed: dict = {}
    for symbol in symbols:
        rows = recent_daily_bars(symbol, days)
        for index in range(19, len(rows)):
            window = rows[index - 19:index + 1]
            average_dollars = sum(float(bar["close"]) * float(bar.get("volume") or 0)
                                  for bar in window) / 20
            close = float(rows[index]["close"])
            if (close >= settings.min_symbol_price
                    and average_dollars >= settings.min_avg_dollar_volume):
                from datetime import date as _date
                allowed.setdefault(_date.fromisoformat(rows[index]["time"]),
                                   set()).add(symbol)
    return allowed


def build_daily_variants(regime_smas: list[int]) -> list[dict]:
    variants = [{"regime_filter_enabled": False, "regime_sma": 200,
                 "label": "no-regime"}]
    for sma in regime_smas:
        variants.append({"regime_filter_enabled": True, "regime_sma": sma,
                         "label": f"regime{sma}"})
    return variants


def _row_from_result(result: dict, label: str, variant: dict, cost: float,
                     min_oos_trades: int, mandate: str = "relative",
                     trials: int = 1, equivalent: bool = True) -> dict:
    out_of_sample = result.get("out_of_sample") or {}
    significance = out_of_sample.get("significance") or {}
    metrics = out_of_sample.get("metrics") or {}
    benchmark_relative = out_of_sample.get("benchmark_relative") or {}
    in_sample = result.get("in_sample") or {}
    mean_return = significance.get("mean")
    return {
        "variant": variant,
        "label": label,
        "is_trades": (in_sample.get("significance") or {}).get("n", 0),
        "oos_trades": significance.get("n", 0),
        "oos_gross_pct": (mean_return + cost if mean_return is not None else None),
        "oos_net_pct": mean_return,
        "oos_ci_low": significance.get("ci_low"),
        "oos_ci_high": significance.get("ci_high"),
        "oos_pf": metrics.get("profit_factor"),
        "oos_return_pct": metrics.get("total_return_pct"),
        "oos_exposure_pct": metrics.get("average_exposure_pct"),
        "oos_excess_pct": benchmark_relative.get("mean_excess_pct"),
        "oos_excess_ci_low": benchmark_relative.get("ci_low_pct"),
        "validated": validation_verdict(
            significance, min_oos_trades, benchmark_relative, mandate=mandate,
            trials=trials) and equivalent,
        "live_equivalent": equivalent,
        "result": result,
        "benchmark_relative": benchmark_relative,
    }


def run_daily_grid(bars_by_symbol: dict[str, list[dict]],
                   regime_bars: list[dict], sectors: dict[str, str],
                   base_config: dict, variants: list[dict], *,
                   persist: bool = False, min_oos_trades: int = 30,
                   confidence: float = 0.95,
                   splits: list[float] | None = None,
                   holdout_ok: dict[str, bool] | None = None) -> list[dict]:
    """Daily counterpart of run_grid, with the same stability rule."""
    fractions = [float(item) for item in
                 (splits or [base_config.get("split_fraction", 0.7)])]
    cost = 2.0 * float(base_config["cost_bps_per_side"]) / 100.0
    rows = []
    for variant in variants:
        base_variant = {**base_config, **variant}
        per_split = []
        for fraction in fractions:
            config = {**base_variant, "split_fraction": fraction}
            result = simulate_daily_portfolio(
                bars_by_symbol, config, sectors=sectors,
                validation={"confidence": confidence, "trials": len(variants)},
                regime_bars=regime_bars)
            per_split.append({
                "split": fraction, "config": config, "result": result,
                "row": _row_from_result(
                    result, str(variant.get("label", "daily")), variant,
                    cost, min_oos_trades,
                    mandate=config.get("mandate", "relative"),
                    trials=len(variants),
                    equivalent=live_equivalent(config, allow_regime=True)),
            })
        worst = min(per_split,
                    key=lambda item: (item["row"]["oos_net_pct"] is None,
                                      item["row"]["oos_net_pct"] or 0.0))
        stable = all(item["row"]["validated"] for item in per_split)
        row = dict(worst["row"])
        row.update({
            "splits": [
                {"split": item["split"],
                 "oos_trades": item["row"]["oos_trades"],
                 "net_pct": item["row"]["oos_net_pct"],
                 "ci_low": item["row"]["oos_ci_low"],
                 "ci_high": item["row"]["oos_ci_high"],
                 "passed": item["row"]["validated"]}
                for item in per_split],
            "worst_split": worst["split"],
            "stable": stable,
            "holdout_passed": (holdout_ok.get(str(variant.get("label", "daily")))
                               if holdout_ok else None),
            "validated": stable and (holdout_ok.get(
                str(variant.get("label", "daily"))) is not False
                if holdout_ok else True),
        })
        if persist:
            for item in per_split:
                identity = config_key(
                    "daily-swing-core", daily_validation_params(item["config"]))
                significance = (item["result"].get("out_of_sample") or {}).get(
                    "significance") or {}
                save_strategy_validation(
                    identity["key"], "daily-swing-core-v1", identity["config"],
                    int(significance.get("n") or 0), significance.get("mean"),
                    significance.get("ci_low"), significance.get("ci_high"),
                    bool(item["row"]["validated"] and stable),
                    {
                        "basis": "out_of_sample",
                        "config": item["config"],
                        "split_fraction": item["split"],
                        "stable": stable,
                        "splits": [entry["split"] for entry in per_split],
                        "benchmark_relative_out_of_sample":
                            item["row"]["benchmark_relative"],
                        "in_sample": item["result"].get("in_sample"),
                        "out_of_sample": item["result"].get("out_of_sample"),
                        "metrics": item["result"].get("metrics"),
                        "period": item["result"].get("period"),
                    },
                    scheme_version=identity["scheme_version"],
                )
        rows.append(row)
    rows.sort(key=lambda item: (
        item["oos_gross_pct"] is None, -(item["oos_gross_pct"] or 0.0)))
    return rows


def print_table(rows: list[dict]) -> None:
    header = (f"{'variant':34s} {'ISn':>4s} {'OOSn':>5s} {'OOS gross':>10s} "
              f"{'OOS net':>9s} {'OOS 95% CI':>19s} {'excess':>9s} {'exCIlo':>8s} "
              f"{'PF':>5s} {'dd':>7s} {'exp':>6s} {'cost':>6s} {'stable':>6s} "
              f"{'hold':>5s} {'live':>5s} {'promoted':>8s}")
    print(header)
    print("-" * len(header))
    for row in rows:
        gross = "-" if row["oos_gross_pct"] is None else f"{row['oos_gross_pct']:+.3f}%"
        net = "-" if row["oos_net_pct"] is None else f"{row['oos_net_pct']:+.3f}%"
        if row["oos_ci_low"] is None:
            interval = "-"
        else:
            interval = f"{row['oos_ci_low']:+.3f} .. {row['oos_ci_high']:+.3f}"
        excess = ("-" if row["oos_excess_pct"] is None
                  else f"{row['oos_excess_pct']:+.3f}%")
        excess_low = ("-" if row["oos_excess_ci_low"] is None
                      else f"{row['oos_excess_ci_low']:+.3f}")
        pf = "-" if row["oos_pf"] is None else f"{row['oos_pf']:.2f}"
        def fmt(value, scale=1.0, suffix=""):
            return "-" if value is None else f"{value * scale:+.2f}{suffix}"

        print(f"{row['label']:34s} {row['is_trades']:4d} {row['oos_trades']:5d} "
              f"{gross:>10s} {net:>9s} {interval:>19s} {excess:>9s} "
              f"{excess_low:>8s} {pf:>5s} "
              f"{fmt(row.get('oos_drawdown_pct'), 1.0, '%'):>7s} "
              f"{fmt(row.get('oos_exposure_pct'), 1.0, '%'):>6s} "
              f"{fmt(row.get('oos_cost_drag_pct'), 1.0, '%'):>6s} "
              f"{('yes' if row.get('stable') else 'no'):>6s} "
              f"{(('yes' if row.get('holdout_passed') else 'no')
                  if row.get('holdout_passed') is not None else '-'):>5s} "
              f"{('yes' if row.get('live_equivalent') else 'no'):>5s} "
              f"{'yes' if row['validated'] else 'no':>8s}")


def resolve_symbols(explicit: str | None, limit: int,
                    source: str = "snapshot") -> list[str]:
    if explicit:
        symbols = [item.strip().upper() for item in explicit.split(",") if item.strip()]
    elif source == "database":
        from app.database import stored_symbols

        symbols = stored_symbols()
        if not symbols:
            raise ValueError("No stored bars; backfill the minute history first")
    else:
        symbols = [row["symbol"] for row in latest_universe_snapshot()
                   if row.get("selected")]
    if not symbols:
        raise ValueError("No symbols selected; run ingestion first or pass --symbols")
    return sorted(dict.fromkeys(symbols))[:max(1, limit)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["intraday", "daily"], default="intraday")
    parser.add_argument("--days", type=int, default=None,
                        help="Stored bars per symbol (default 12000 intraday, 700 daily)")
    parser.add_argument("--symbols", default=None,
                        help="Comma-separated symbols; defaults to the selected universe")
    parser.add_argument("--max-symbols", type=int,
                        default=settings.portfolio_backtest_max_symbols)
    parser.add_argument("--spreads", default="0.001,0.0015,0.002,0.003")
    parser.add_argument("--rsis", default="55,60,65")
    parser.add_argument("--fast-slows", default="5:20",
                        help="Comma-separated fast:slow pairs, e.g. 5:20,10:40")
    parser.add_argument("--exit-styles", default="signal",
                        help="Comma-separated signal, protective_only, trailing")
    parser.add_argument("--premises", default="sma_crossover",
                        help="Comma-separated sma_crossover, opening_range_breakout, "
                             "gap_up; spread and RSI apply only to the SMA premise")
    parser.add_argument("--min-holds", default=None,
                        help="Comma-separated minimum hold in minutes before an exit")
    parser.add_argument("--exit-confirmations", default=None,
                        help="Comma-separated exit-confirmation spreads, e.g. 0,0.0015")
    parser.add_argument("--resamples", default=None,
                        help="Comma-separated bar sizes in minutes, e.g. 1,5")
    parser.add_argument("--stop-atr-multiples", default=None,
                        help="Comma-separated ATR multiples for the protective stop; "
                             "0 keeps the flat stop_loss_pct")
    parser.add_argument("--entry-fills", default=None,
                        help="Comma-separated next_open, passive_limit: rest at the "
                             "signal price instead of paying the next open")
    parser.add_argument("--passive-offsets", default=None,
                        help="Comma-separated limit offsets below the signal close")
    parser.add_argument("--mr-entry-rsis", default=None,
                        help="Comma-separated RSI levels for mean-reversion entries")
    parser.add_argument("--mr-deviations", default=None,
                        help="Comma-separated VWAP deviations for mean-reversion entries")
    parser.add_argument("--atr-multiples", default=None,
                        help="Comma-separated ATR multiples, e.g. 1.5,2,3: require the "
                             "crossover spread to exceed the symbol's own volatility")
    parser.add_argument("--calibrate-costs", action="store_true",
                        help="Replace --cost-bps with the per-side cost implied by "
                             "realized adverse slippage on closed trades")
    parser.add_argument("--constituents-dir", default=None,
                        help="Directory of dated ETF constituent snapshots "
                             "(YYYY-MM-DD*.csv|xlsx); membership applies as-of each date")
    parser.add_argument("--universe-source", choices=["snapshot", "database"],
                        default="snapshot",
                        help="database builds the research universe from stored bars "
                             "instead of today's ETF snapshot")
    parser.add_argument("--holdout-start", default=None,
                        help="ISO date; bars from here to --holdout-end are held out "
                             "of tuning and checked once as confirmation")
    parser.add_argument("--holdout-end", default=None,
                        help="ISO end date (exclusive) of the holdout window")
    parser.add_argument("--splits", default=None,
                        help="Comma-separated chronological split fractions, e.g. "
                             "0.5,0.6,0.7; a variant is stable only if every split passes")
    parser.add_argument("--point-in-time-universe", action="store_true",
                        help="Only trade a symbol on sessions where its own trailing "
                             "price and dollar volume would have passed the live screen")
    parser.add_argument("--relative-strength-bars", default=None,
                        help="Comma-separated lookbacks in bars: a buy also needs the "
                             "symbol to outperform the regime symbol over the window")
    parser.add_argument("--rankings", default=None,
                        help="Comma-separated none, spread, rsi: how contemporaneous "
                             "buy signals compete for limited position slots")
    parser.add_argument("--entry-cutoffs", default=None,
                        help="Comma-separated minutes before the close after which no "
                             "new intraday entry is allowed, e.g. 240 stops at 12:00 ET")
    parser.add_argument("--regime-smas", default="50,100,200",
                        help="Regime moving-average periods. Daily mode builds the "
                             "regime matrix; intraday mode adds gated variants and "
                             "treats 0 as the ungated baseline, e.g. 0,100")
    parser.add_argument("--regime-symbol", default="SPY",
                        help="Daily mode: symbol that defines the risk regime")
    parser.add_argument("--cost-bps", type=float, default=None,
                        help="Per-side cost; defaults to BACKTEST_COST_BPS")
    parser.add_argument("--split-fraction", type=float, default=0.7)
    parser.add_argument("--min-oos-trades", type=int,
                        default=settings.validation_min_trades)
    parser.add_argument("--starting-equity", type=float, default=None,
                        help="Override the capital base; defaults to live account equity")
    parser.add_argument("--mandate", choices=["relative", "absolute"],
                        default=None,
                        help="relative also requires a positive benchmark-relative edge; "
                             "defaults to the mandate for the selected mode")
    parser.add_argument("--persist", action="store_true",
                        help="Store each verdict in strategy_validation")
    args = parser.parse_args()
    splits = _floats(args.splits) if args.splits else None
    holdout = None
    if args.holdout_start or args.holdout_end:
        if not (args.holdout_start and args.holdout_end):
            raise SystemExit("--holdout-start and --holdout-end must be given together")
        holdout_start = date.fromisoformat(args.holdout_start)
        holdout_end = date.fromisoformat(args.holdout_end)
        if holdout_start >= holdout_end:
            raise SystemExit("--holdout-start must be earlier than --holdout-end")
        holdout = (holdout_start, holdout_end)
    if args.persist and (not splits or len(splits) < 2):
        raise SystemExit(
            "--persist requires --splits with at least two fractions: a single "
            "chronological cut is not evidence of stability")
    mandate = args.mandate or (
        settings.daily_validation_mandate if args.mode == "daily"
        else settings.validation_mandate)
    if not 0.5 <= args.split_fraction <= 0.9:
        raise SystemExit("--split-fraction must be between 0.5 and 0.9")
    if args.starting_equity is not None and args.starting_equity < 1_000:
        raise SystemExit("--starting-equity must be at least 1000")
    try:
        symbols = resolve_symbols(args.symbols, args.max_symbols, args.universe_source)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    init_db()
    if args.starting_equity is None:
        snapshot = latest_account_snapshot()
        if snapshot is None:
            raise SystemExit(
                "No account snapshot is available to determine equity; run "
                "reconciliation or pass --starting-equity")
        starting_equity = float(snapshot["equity"])
    else:
        starting_equity = args.starting_equity
    if starting_equity <= 0:
        raise SystemExit("starting equity must be positive")

    if args.mode == "daily":
        days = args.days if args.days is not None else 700
        regime_smas = _ints(args.regime_smas)
        bars_by_symbol = {}
        for symbol in symbols:
            rows = recent_daily_bars(symbol, days)
            if len(rows) >= 220:
                bars_by_symbol[symbol] = rows
        if not bars_by_symbol:
            raise SystemExit("No stored daily bars; run backfill --timeframe day")
        regime_bars = recent_daily_bars(args.regime_symbol.upper(), days)
        if len(regime_bars) < max(regime_smas) + 1:
            raise SystemExit(
                f"Not enough daily bars for regime symbol {args.regime_symbol}; "
                "backfill it first")
        base_config = daily_config(
            settings, starting_equity, cost_bps=args.cost_bps,
            split_fraction=args.split_fraction, mandate=mandate)
        variants = build_daily_variants(regime_smas)
        sectors_all = {symbol: sector_for_symbol(symbol, settings)
                       for symbol in bars_by_symbol}
        holdout_ok = None
        if holdout:
            tuning, held = split_by_window(bars_by_symbol, *holdout)
            if not held:
                raise SystemExit("The holdout window contains no stored bars")
            held_rows = run_daily_grid(
                held, regime_bars, sectors_all, base_config, variants,
                min_oos_trades=args.min_oos_trades,
                confidence=settings.validation_confidence, splits=[1.0])
            holdout_ok = {str(row["variant"].get("label", "daily")):
                          bool(row["validated"]) for row in held_rows}
            log.info("Holdout %s..%s: %s of %s variants pass",
                     holdout[0], holdout[1], sum(holdout_ok.values()), len(holdout_ok))
            bars_by_symbol = tuning
        sectors = {symbol: sectors_all[symbol] for symbol in bars_by_symbol}
        log.info("Running %s daily variants over %s symbols and %s bars",
                 len(variants), len(bars_by_symbol),
                 sum(len(rows) for rows in bars_by_symbol.values()))
        rows = run_daily_grid(
            bars_by_symbol, regime_bars, sectors, base_config, variants,
            persist=args.persist, min_oos_trades=args.min_oos_trades,
            confidence=settings.validation_confidence, splits=splits,
            holdout_ok=holdout_ok)
    else:
        days = args.days if args.days is not None else 12000
        bars_by_symbol = {}
        for symbol in symbols:
            rows = recent_bars(symbol, days)
            if rows:
                bars_by_symbol[symbol] = rows
        if not bars_by_symbol:
            raise SystemExit("No stored minute bars; run app.services.backfill first")
        base_config = {
            "starting_equity": starting_equity,
            "intraday_allocation_pct": settings.intraday_allocation_pct,
            "stop_loss_pct": settings.stop_loss_pct,
            "take_profit_pct": settings.take_profit_pct,
            "cost_bps_per_side": (settings.backtest_cost_bps
                                  if args.cost_bps is None else args.cost_bps),
            "max_trade_risk_pct": min(settings.max_trade_risk_pct, 0.01),
            "max_portfolio_open_risk_pct": settings.max_portfolio_open_risk_pct,
            "max_symbol_exposure_pct": settings.max_symbol_exposure_pct,
            "max_sector_exposure_pct": settings.max_sector_exposure_pct,
            "max_open_positions": settings.max_open_positions,
            "intraday_entry_start_minutes": settings.intraday_entry_start_minutes,
            "intraday_entry_cutoff_minutes": settings.intraday_entry_cutoff_minutes,
            "intraday_flatten_minutes": settings.intraday_flatten_minutes,
            "split_fraction": args.split_fraction,
            "mandate": mandate,
        }
        intraday_regime_smas = _ints(args.regime_smas) if args.regime_smas else None
        variants = build_variants(
            _floats(args.spreads), _floats(args.rsis),
            _fast_slows(args.fast_slows),
            [item.strip() for item in args.exit_styles.split(",") if item.strip()],
            [item.strip() for item in args.premises.split(",") if item.strip()],
            _ints(args.entry_cutoffs) if args.entry_cutoffs else None,
            intraday_regime_smas,
            _floats(args.min_holds) if args.min_holds else None,
            _floats(args.exit_confirmations) if args.exit_confirmations else None,
            _ints(args.resamples) if args.resamples else None,
            [item.strip() for item in args.rankings.split(",") if item.strip()]
            if args.rankings else None,
            _ints(args.relative_strength_bars) if args.relative_strength_bars else None,
            _floats(args.atr_multiples) if args.atr_multiples else None,
            _floats(args.mr_entry_rsis) if args.mr_entry_rsis else None,
            _floats(args.mr_deviations) if args.mr_deviations else None,
            [item.strip() for item in args.entry_fills.split(",") if item.strip()]
            if args.entry_fills else None,
            _floats(args.passive_offsets) if args.passive_offsets else None,
            _floats(args.stop_atr_multiples) if args.stop_atr_multiples else None,
        )
        benchmark_bars = None
        if args.relative_strength_bars:
            benchmark_bars = recent_bars(args.regime_symbol.upper(), days)
            if not benchmark_bars:
                raise SystemExit(
                    f"No stored minute bars for benchmark {args.regime_symbol}; "
                    "backfill it first")
        regime_bars = None
        if any(sma > 0 for sma in (intraday_regime_smas or [])):
            regime_bars = recent_daily_bars(
                args.regime_symbol.upper(),
                max(400, max(intraday_regime_smas) + 60))
            if len(regime_bars) < max(intraday_regime_smas) + 1:
                raise SystemExit(
                    f"Not enough stored daily bars for regime symbol "
                    f"{args.regime_symbol}; backfill it first")
        if args.calibrate_costs:
            calibration = realized_cost_bps()
            if calibration:
                base_config["cost_bps_per_side"] = round(
                    calibration["per_side_bps"], 4)
                log.info(
                    "Calibrated cost %.2f bps per side from %s closed trades "
                    "(entry %.2f, exit %.2f)", calibration["per_side_bps"],
                    calibration["trades"], calibration["entry_bps"],
                    calibration["exit_bps"])
            else:
                log.warning("No slippage data to calibrate costs; keeping %.2f",
                            base_config["cost_bps_per_side"])
        universe_by_session = None
        if args.point_in_time_universe:
            universe_by_session = point_in_time_universe(list(bars_by_symbol), 700, settings)
            log.info("Point-in-time universe covers %s sessions",
                     len(universe_by_session))
        if args.constituents_dir:
            from app.constituents import load_snapshots, membership_by_session

            snapshots = load_snapshots(args.constituents_dir)
            if not snapshots:
                raise SystemExit(
                    f"No usable constituent snapshots in {args.constituents_dir}")
            sessions = sorted({bar["ts"].date() for bars in bars_by_symbol.values()
                               for bar in bars})
            historical = membership_by_session(snapshots, sessions)
            if universe_by_session is None:
                universe_by_session = historical
            else:
                universe_by_session = {
                    session: members & historical.get(session, set())
                    for session, members in universe_by_session.items()
                    if session in historical}
            log.info("Constituent history: %s snapshots, %s sessions covered",
                     len(snapshots), len(universe_by_session))
        sectors_all = {symbol: sector_for_symbol(symbol, settings)
                       for symbol in bars_by_symbol}
        holdout_ok = None
        if holdout:
            tuning, held = split_by_window(bars_by_symbol, *holdout)
            if not held:
                raise SystemExit("The holdout window contains no stored bars")
            held_rows = run_grid(
                held, sectors_all, base_config, variants,
                min_oos_trades=args.min_oos_trades,
                confidence=settings.validation_confidence, splits=[1.0],
                benchmark_bars=benchmark_bars)
            holdout_ok = {row["label"]: bool(row["validated"]) for row in held_rows}
            log.info("Holdout %s..%s: %s of %s variants pass",
                     holdout[0], holdout[1], sum(holdout_ok.values()), len(holdout_ok))
            bars_by_symbol = tuning
        sectors = {symbol: sectors_all[symbol] for symbol in bars_by_symbol}
        log.info("Running %s variants over %s symbols and %s bars",
                 len(variants), len(bars_by_symbol),
                 sum(len(rows) for rows in bars_by_symbol.values()))
        rows = run_grid(
            bars_by_symbol, sectors, base_config, variants,
            persist=args.persist, min_oos_trades=args.min_oos_trades,
            confidence=settings.validation_confidence,
            regime_bars=regime_bars, benchmark_bars=benchmark_bars,
            universe_by_session=universe_by_session, splits=splits,
            holdout_ok=holdout_ok)

    print_table(rows)
    promoted = [row for row in rows if row["validated"]]
    mandate_note = ("and out-of-sample excess return over the same-exposure benchmark "
                    "also above zero" if mandate == "relative"
                    else "only; absolute mandate ignores the benchmark test")
    multi = [row for row in rows if len(row.get("splits") or []) > 1]
    if multi:
        print("\nby split (out-of-sample net per trade):")
        for row in multi:
            parts = "  ".join(
                f"{item['split']:g} {item['net_pct']:+.3f}%"
                f"({'pass' if item['passed'] else 'fail'})"
                for item in row["splits"] if item.get("net_pct") is not None)
            print(f"  {row['label']:34s} {parts}")
    print(f"\npromoted {len(promoted)} of {len(rows)} variants under the "
          f"{mandate} mandate (out-of-sample trade CI above zero, at least "
          f"{args.min_oos_trades} trades {mandate_note})")
    if promoted:
        print("strictly promote on out-of-sample evidence only; this is not a guarantee.")


if __name__ == "__main__":
    main()
