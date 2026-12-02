"""Portfolio-level walk-forward simulation of the intraday strategy.

The per-symbol research endpoint cannot answer whether the strategy is worth
running: it has no capital limits, no concurrency, and no shared cash. This
simulator applies the live constraints (pool budget, symbol and sector caps,
open-risk cap, entry window/cutoff, end-of-day flattening, per-side costs) to all
watchlist symbols at once, and reports the uncertainty around the result.
"""
import math
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app.services.signals import rsi
from app.validation import significance_summary

NY = ZoneInfo("America/New_York")
POOL_WEIGHTS = {"intraday": 0.10, "swing": 0.30, "core": 0.60}
PERIODS_PER_YEAR = 390 * 252

DEFAULT_CONFIG = {
    "pool": "intraday",
    "intraday_allocation_pct": 0.10,
    "fast_bars": 5,
    "slow_bars": 20,
    "min_spread_pct": 0.001,
    "min_buy_rsi": 55.0,
    "stop_loss_pct": 0.02,
    "take_profit_pct": 0.04,
    "cost_bps_per_side": 5.0,
    "max_trade_risk_pct": 0.01,
    "max_portfolio_open_risk_pct": 0.02,
    "max_symbol_exposure_pct": 0.05,
    "max_sector_exposure_pct": 0.25,
    "max_open_positions": 20,
    "max_shares_per_order": 100,
    "fractional_shares": True,
    "intraday_entry_start_minutes": 5,
    "intraday_entry_cutoff_minutes": 30,
    "intraday_flatten_minutes": 10,
    "min_hold_minutes": 0,
    "exit_confirmation_spread_pct": 0.0,
    # signal: exit on the reverse crossover; protective_only: stop/target/flatten
    # only; trailing: protective stop ratcheted behind the high.
    "exit_style": "signal",
    "trailing_stop_pct": 0.0,
    # Aggregate minute bars into N-minute bars before evaluating signals.
    "resample_minutes": 1,
    # sma_crossover: 5/20 state changes; opening_range_breakout: first break of the
    # session's opening range; gap_up: long a session opening above the prior close.
    "premise": "sma_crossover",
    "opening_range_minutes": 15,
    "gap_up_pct": 0.005,
    # Block new entries while the regime symbol's prior completed daily close is
    # at or below its moving average, mirroring the live daily-sleeve filter.
    # none: fill free slots in symbol order; spread/rsi: prefer the strongest
    # contemporaneous signal when more candidates exist than free slots.
    "signal_ranking": "none",
    # Require the symbol to outperform the benchmark over this many bars; 0 disables.
    "relative_strength_bars": 0,
    # Express the entry separation as a multiple of the symbol's own ATR instead of
    # a flat percentage; 0 disables and leaves min_spread_pct as the only floor.
    "atr_spread_period": 30,
    "atr_spread_multiple": 0.0,
    # Scale the protective stop to the symbol's own volatility; 0 keeps stop_loss_pct.
    "stop_atr_multiple": 0.0,
    # mean_reversion premise: buy a stretched move below the session VWAP.
    "mr_entry_rsi": 30.0,
    "mr_deviation_pct": 0.005,
    "mr_stop_pct": 0.0075,
    "mr_target_pct": 0.005,
    "mr_rsi_period": 14,
    # next_open: fill at the next bar's open (market). passive_limit: rest at the
    # signal close and fill only if a later bar trades through it.
    "entry_fill": "next_open",
    "passive_offset_pct": 0.0,
    "passive_timeout_bars": 5,
    "regime_filter_enabled": False,
    "regime_sma": 200,
    # Chronological in-sample share of the window; the remainder is out-of-sample.
    "split_fraction": 0.7,
}


def _as_datetime(value) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _minutes_to_close(moment: datetime) -> float:
    local = moment.astimezone(NY)
    return 16 * 60 - (local.hour * 60 + local.minute)


def _regime_lookup(bars: list[dict] | None, period: int):
    """Prior-close regime observations from daily bars, aligned to their dates."""
    if not bars or period <= 0:
        return [], []
    normalized = sorted((bar["time"], float(bar["close"])) for bar in bars)
    days = [date.fromisoformat(day) for day, _ in normalized]
    closes = [close for _, close in normalized]
    above: list[bool | None] = []
    for index, close in enumerate(closes):
        if index + 1 < period:
            above.append(None)
        else:
            window = closes[index - period + 1:index + 1]
            above.append(close > sum(window) / period)
    return days, above


def _regime_allows(days: list[date], above: list[bool | None], day: date) -> bool:
    """Use the latest observation strictly before the session being traded; fail closed."""
    if not days:
        return False
    index = bisect_left(days, day) - 1
    if index < 0 or above[index] is None:
        return False
    return bool(above[index])


def _minutes_since_open(moment: datetime) -> float:
    local = moment.astimezone(NY)
    return (local.hour * 60 + local.minute) - (9 * 60 + 30)


def _in_regular_session(moment: datetime) -> bool:
    local = moment.astimezone(NY)
    minutes = local.hour * 60 + local.minute
    return local.weekday() < 5 and 9 * 60 + 30 <= minutes < 16 * 60


def _normalize(bars: list[dict]) -> list[dict]:
    normalized = []
    for bar in bars:
        moment = _as_datetime(bar.get("ts", bar.get("time")))
        if not _in_regular_session(moment):
            # The simulator is intraday-only; overnight or stale bars are not tradable.
            continue
        normalized.append({
            "ts": moment,
            "open": float(bar["open"]),
            "high": float(bar.get("high", bar["close"])),
            "low": float(bar.get("low", bar["close"])),
            "close": float(bar["close"]),
        })
    normalized.sort(key=lambda item: item["ts"])
    return normalized


def _rolling(closes: list[float], period: int) -> list[float | None]:
    values: list[float | None] = [None] * len(closes)
    total = 0.0
    for index, close in enumerate(closes):
        total += close
        if index >= period:
            total -= closes[index - period]
        if index >= period - 1:
            values[index] = total / period
    return values


def _resample(bars: list[dict], minutes: int) -> list[dict]:
    """Aggregate normalized minute bars into fixed N-minute OHLC buckets."""
    if minutes <= 1 or not bars:
        return bars
    buckets: dict[int, dict] = {}
    for bar in bars:
        bucket = int(bar["ts"].timestamp() // 60)
        bucket -= bucket % minutes
        item = buckets.get(bucket)
        if item is None:
            buckets[bucket] = {
                "ts": datetime.fromtimestamp(bucket * 60, tz=timezone.utc),
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
            }
            continue
        item["high"] = max(item["high"], bar["high"])
        item["low"] = min(item["low"], bar["low"])
        item["close"] = bar["close"]
    return [buckets[key] for key in sorted(buckets)]


def signal_score(fast: float | None, slow: float | None, ranking: str,
                 rsi_value: float | None = None) -> float:
    """Rank contemporaneous buy signals; higher is better."""
    if ranking == "rsi":
        return float(rsi_value or 0.0)
    if ranking == "spread" and fast is not None and slow:
        return (float(fast) - float(slow)) / float(slow)
    return 0.0


def _rsi_series(closes: list[float], period: int) -> list[float | None]:
    """Wilder-style RSI per bar; None until enough history exists."""
    values: list[float | None] = [None] * len(closes)
    if period < 1 or len(closes) <= period:
        return values
    gains = losses = 0.0
    for index in range(1, period + 1):
        change = closes[index] - closes[index - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    average_gain = gains / period
    average_loss = losses / period
    values[period] = _rsi_from(average_gain, average_loss)
    for index in range(period + 1, len(closes)):
        change = closes[index] - closes[index - 1]
        average_gain = (average_gain * (period - 1) + max(change, 0.0)) / period
        average_loss = (average_loss * (period - 1) + max(-change, 0.0)) / period
        values[index] = _rsi_from(average_gain, average_loss)
    return values


def _rsi_from(average_gain: float, average_loss: float) -> float:
    if average_loss == 0:
        return 100.0 if average_gain > 0 else 50.0
    return 100.0 - (100.0 / (1.0 + average_gain / average_loss))


def _session_vwap(bars: list[dict]) -> list[float | None]:
    """Cumulative volume-weighted average price within each trading session."""
    values: list[float | None] = [None] * len(bars)
    session = None
    notional = volume = 0.0
    for index, bar in enumerate(bars):
        local = bar["ts"].astimezone(NY).date()
        if local != session:
            session = local
            notional = volume = 0.0
        weight = float(bar.get("volume") or 0.0)
        typical = (bar["high"] + bar["low"] + bar["close"]) / 3.0
        notional += typical * (weight or 1.0)
        volume += weight or 1.0
        values[index] = notional / volume if volume else None
    return values


def atr_percentages(bars: list[dict], period: int) -> list[float | None]:
    """Average true range as a share of the close, per bar."""
    if period < 1:
        return [None] * len(bars)
    ranges: list[float] = []
    values: list[float | None] = []
    previous_close = None
    for bar in bars:
        true_range = bar["high"] - bar["low"]
        if previous_close is not None:
            true_range = max(true_range,
                             abs(bar["high"] - previous_close),
                             abs(bar["low"] - previous_close))
        ranges.append(true_range)
        previous_close = bar["close"]
        if len(ranges) < period or bar["close"] <= 0:
            values.append(None)
            continue
        window = ranges[-period:]
        values.append(sum(window) / period / bar["close"])
    return values


def stop_percentage(configured: float, multiple: float,
                    atr_value: float | None) -> float:
    """Effective stop: the configured distance, or a volatility-scaled one."""
    if multiple <= 0 or not atr_value:
        return configured
    return min(max(multiple * atr_value, 0.002), 0.05)


def trailing_returns(bars: list[dict], back: int) -> dict:
    """Timestamp -> close change across `back` bars, used for relative strength."""
    returns = {}
    if back < 1:
        return returns
    for index in range(back, len(bars)):
        previous = bars[index - back]["close"]
        if previous > 0:
            returns[bars[index]["ts"]] = bars[index]["close"] / previous - 1.0
    return returns


def relative_strength_ok(frame: dict, index: int, back: int,
                         benchmark_returns: dict) -> bool:
    """A buy needs the symbol to outperform the benchmark over the same window."""
    if back < 1:
        return True
    if index < back:
        return False
    previous = frame["bars"][index - back]["close"]
    if previous <= 0:
        return False
    symbol_return = frame["bars"][index]["close"] / previous - 1.0
    benchmark_return = benchmark_returns.get(frame["bars"][index]["ts"])
    if benchmark_return is None:
        return False
    return symbol_return > benchmark_return


def ordered_candidates(candidates: list[tuple], ranking: str) -> list[tuple]:
    """Highest score first when ranking is enabled, stable symbol order otherwise."""
    if ranking == "none":
        return candidates
    return sorted(candidates, key=lambda item: (-item[0], item[1]))


def _prepare(bars: list[dict], config: dict) -> dict:
    closes = [bar["close"] for bar in bars]
    fast = _rolling(closes, int(config["fast_bars"]))
    slow = _rolling(closes, int(config["slow_bars"]))
    above: list[bool | None] = [None] * len(bars)
    confirmed: list[bool] = [False] * len(bars)
    atr = atr_percentages(bars, int(config.get("atr_spread_period") or 0))
    for index in range(len(bars)):
        if fast[index] is None or slow[index] is None:
            continue
        above[index] = fast[index] > slow[index]
        if index and above[index] and not above[index - 1]:
            spread = (fast[index] - slow[index]) / slow[index] if slow[index] else 0.0
            window = closes[max(0, index - int(config["slow_bars"]) + 1):index + 1]
            floor = float(config["min_spread_pct"])
            multiple = float(config.get("atr_spread_multiple") or 0.0)
            if multiple > 0 and atr[index] is not None:
                floor = max(floor, multiple * atr[index])
            confirmed[index] = (spread >= floor
                                and rsi(window) >= float(config["min_buy_rsi"]))
    premise = str(config["premise"])
    orb_entry = [False] * len(bars)
    orb_stops: dict[int, float] = {}
    if premise == "opening_range_breakout":
        window = int(config["opening_range_minutes"])
        highs: dict[int, float] = {}
        lows: dict[int, float] = {}
        for bar in bars:
            local = bar["ts"].astimezone(NY)
            elapsed = (local.hour * 60 + local.minute) - (9 * 60 + 30)
            if elapsed < 0 or elapsed >= window:
                continue
            day = local.toordinal()
            highs[day] = max(highs.get(day, bar["high"]), bar["high"])
            lows[day] = min(lows.get(day, bar["low"]), bar["low"])
        broken: set[int] = set()
        for index, bar in enumerate(bars):
            local = bar["ts"].astimezone(NY)
            elapsed = (local.hour * 60 + local.minute) - (9 * 60 + 30)
            day = local.toordinal()
            if elapsed < window or day in broken or day not in highs:
                continue
            if bar["close"] > highs[day]:
                orb_entry[index] = True
                orb_stops[index] = lows[day]
                broken.add(day)
    gap_entry = [False] * len(bars)
    if premise == "gap_up":
        threshold = float(config["gap_up_pct"])
        previous_close = None
        current_day = None
        for index, bar in enumerate(bars):
            day = bar["ts"].astimezone(NY).toordinal()
            if day != current_day:
                if (previous_close
                        and bar["open"] / previous_close - 1.0 >= threshold):
                    gap_entry[index] = True
                current_day = day
            previous_close = bar["close"]
    mr_entry = [False] * len(bars)
    vwap_series: list[float | None] = [None] * len(bars)
    if premise == "mean_reversion":
        rsi_values = _rsi_series(closes, int(config.get("mr_rsi_period") or 14))
        vwap_series = _session_vwap(bars)
        entry_rsi = float(config["mr_entry_rsi"])
        deviation = float(config["mr_deviation_pct"])
        for index, bar in enumerate(bars):
            vwap = vwap_series[index]
            if vwap is None or rsi_values[index] is None:
                continue
            if rsi_values[index] <= entry_rsi and bar["close"] <= vwap * (1.0 - deviation):
                mr_entry[index] = True
    index_by_ts = {bar["ts"]: index for index, bar in enumerate(bars)}
    return {"bars": bars, "above": above, "confirmed": confirmed, "atr": atr,
            "mr_entry": mr_entry, "vwap": vwap_series,
            "fast": fast, "slow": slow, "index": index_by_ts,
            "orb_entry": orb_entry, "orb_stops": orb_stops,
            "gap_entry": gap_entry}


def _exit_confirmed(frame: dict, index: int, spread_pct: float) -> bool:
    """A bearish crossover must clear the same kind of threshold as a buy."""
    fast = frame["fast"][index]
    slow = frame["slow"][index]
    if fast is None or slow is None or slow <= 0:
        return False
    return (slow - fast) / slow >= spread_pct


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _metrics(equity_points: list[tuple[datetime, float]], exposures: list[float],
             trades: list[dict], turnover: float, cost: float) -> dict:
    if not equity_points:
        return {"total_return_pct": None, "max_drawdown_pct": None,
                "sharpe_annualized": None, "average_exposure_pct": None,
                "turnover_ratio": None, "cost_drag_pct": None}
    equities = [value for _, value in equity_points]
    starting = equities[0]
    final = equities[-1]
    returns = [equities[index] / equities[index - 1] - 1.0
               for index in range(1, len(equities)) if equities[index - 1] > 0]
    mean_return = sum(returns) / len(returns) if returns else 0.0
    variance = (sum((value - mean_return) ** 2 for value in returns) / (len(returns) - 1)
                if len(returns) > 1 else 0.0)
    stddev = math.sqrt(variance)
    peak = equities[0]
    max_drawdown = 0.0
    for value in equities:
        peak = max(peak, value)
        if peak:
            max_drawdown = min(max_drawdown, value / peak - 1.0)
    average_equity = sum(equities) / len(equities)
    return {
        "total_return_pct": (final / starting - 1.0) * 100 if starting else None,
        "max_drawdown_pct": max_drawdown * 100,
        "sharpe_annualized": (mean_return / stddev * math.sqrt(PERIODS_PER_YEAR)
                              if stddev else 0.0),
        "average_exposure_pct": (
            sum(exposures) / len(exposures) * 100 if exposures else None),
        "turnover_ratio": turnover / average_equity if average_equity else None,
        "cost_drag_pct": cost / average_equity * 100 if average_equity else None,
    }


def _trade_summary(trades: list[dict]) -> dict:
    net = [trade["net_return_pct"] for trade in trades]
    wins = [value for value in net if value > 0]
    losses = [value for value in net if value < 0]
    return {
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": len(wins) / len(net) * 100 if net else None,
        "profit_factor": sum(wins) / abs(sum(losses)) if losses else None,
        "average_net_trade_return_pct": sum(net) / len(net) if net else None,
    }


def simulate_portfolio(bars_by_symbol: dict[str, list[dict]], config: dict | None = None,
                       sectors: dict[str, str] | None = None,
                       validation: dict | None = None,
                       regime_bars: list[dict] | None = None,
                       benchmark_bars: list[dict] | None = None,
                       universe_by_session: dict | None = None) -> dict:
    """Run one portfolio simulation over every supplied symbol.

    Signals are evaluated on bar closes, entries and signal exits fill at the next
    bar open, and protective exits fill at the stop/target price (the stop is
    assumed first when a bar touches both). Positions cannot exceed the intraday
    pool budget, symbol, sector, statement-cash, open-risk, or share limits.
    """
    effective = dict(DEFAULT_CONFIG)
    effective.update(config or {})
    if (config or {}).get("starting_equity") is None:
        raise ValueError(
            "starting_equity is required; pass the account equity, not a default")
    sectors = sectors or {}
    pool = str(effective["pool"])
    pool_weight = float(effective["intraday_allocation_pct"])
    if pool != "intraday":
        raise ValueError("The portfolio simulator currently supports the intraday pool only")
    exit_style = str(effective["exit_style"])
    if exit_style not in {"signal", "protective_only", "trailing"}:
        raise ValueError("exit_style must be signal, protective_only, or trailing")
    ranking = str(effective["signal_ranking"])
    if ranking not in {"none", "spread", "rsi"}:
        raise ValueError("signal_ranking must be none, spread, or rsi")
    entry_fill = str(effective["entry_fill"])
    if entry_fill not in {"next_open", "passive_limit"}:
        raise ValueError("entry_fill must be next_open or passive_limit")
    if entry_fill == "passive_limit" and int(effective["passive_timeout_bars"]) < 1:
        raise ValueError("passive_timeout_bars must be at least 1")
    if float(effective["trailing_stop_pct"]) < 0:
        raise ValueError("trailing_stop_pct cannot be negative")
    if exit_style == "trailing" and float(effective["trailing_stop_pct"]) <= 0:
        raise ValueError("trailing exit_style requires trailing_stop_pct > 0")
    rs_back = int(effective.get("relative_strength_bars") or 0)
    benchmark_returns = (trailing_returns(benchmark_bars or [], rs_back)
                         if rs_back > 0 else {})
    regime_enabled = bool(effective["regime_filter_enabled"])
    regime_days, regime_above = _regime_lookup(
        regime_bars, int(effective["regime_sma"])) if regime_enabled else ([], [])
    premise = str(effective["premise"])
    if premise not in {"sma_crossover", "opening_range_breakout", "gap_up",
                       "mean_reversion"}:
        raise ValueError(
            "premise must be sma_crossover, opening_range_breakout, gap_up, "
            "or mean_reversion")
    if premise == "opening_range_breakout" and int(effective["opening_range_minutes"]) < 1:
        raise ValueError("opening_range_minutes must be at least 1")
    if int(effective["resample_minutes"]) < 1:
        raise ValueError("resample_minutes must be at least 1")
    if not 0.5 <= float(effective["split_fraction"]) <= 1.0:
        raise ValueError("split_fraction must be between 0.5 and 1.0")

    frames = {}
    for symbol, bars in bars_by_symbol.items():
        normalized = _resample(_normalize(bars), int(effective["resample_minutes"]))
        if not normalized:
            continue
        frames[symbol.upper()] = _prepare(normalized, effective)
    if not frames:
        return {"status": "no_data", "config": effective, "trades": [],
                "metrics": {}, "equity": {}, "significance": significance_summary([])}

    timestamps = sorted({bar["ts"] for frame in frames.values() for bar in frame["bars"]})
    cash = float(effective["starting_equity"])
    positions: dict[str, dict] = {}
    pending: dict[str, str] = {}
    pending_scores: dict[str, float] = {}
    pending_limits: dict[str, float] = {}
    pending_age: dict[str, int] = {}
    pending_stops: dict[str, float] = {}
    last_close: dict[str, float] = {}
    equity_points: list[tuple[datetime, float]] = []
    exposures: list[float] = []
    trades: list[dict] = []
    turnover = 0.0
    total_cost = 0.0
    cost_events: list[tuple[datetime, float]] = []
    turnover_events: list[tuple[datetime, float]] = []
    excess_points: list[tuple[datetime, float]] = []
    cost_rate = float(effective["cost_bps_per_side"]) / 10_000.0

    def position_value() -> float:
        return sum(item["qty"] * last_close.get(symbol, item["entry_price"])
                   for symbol, item in positions.items())

    def open_risk() -> float:
        return sum(item["qty"] * max(item["entry_price"] - item["stop_price"], 0.0)
                   for item in positions.values())

    def exposure_by() -> dict:
        groups = defaultdict(float)
        for symbol, item in positions.items():
            groups["pool"] += item["qty"] * last_close.get(symbol, item["entry_price"])
            groups[f"symbol:{symbol}"] += item["qty"] * last_close.get(symbol, item["entry_price"])
            groups[f"sector:{item['sector']}"] += item["qty"] * last_close.get(
                symbol, item["entry_price"])
        return groups

    def close(symbol: str, price: float, reason: str, moment: datetime) -> None:
        nonlocal cash, turnover, total_cost
        item = positions.pop(symbol)
        notional = item["qty"] * price
        cost = notional * cost_rate
        cash += notional - cost
        turnover += notional
        total_cost += cost
        cost_events.append((moment, cost))
        turnover_events.append((moment, notional))
        gross_pct = (price / item["entry_price"] - 1.0) * 100
        net_pct = gross_pct - 2.0 * float(effective["cost_bps_per_side"]) / 100.0
        trades.append({
            "symbol": symbol,
            "pool": pool,
            "quantity": item["qty"],
            "entry_ts": item["entry_ts"].isoformat(),
            "exit_ts": moment.isoformat(),
            "entry_price": item["entry_price"],
            "exit_price": price,
            "gross_return_pct": gross_pct,
            "net_return_pct": net_pct,
            "exit_reason": reason,
            "holding_minutes": (moment - item["entry_ts"]).total_seconds() / 60.0,
        })

    for moment in timestamps:
        active = []
        for symbol, frame in frames.items():
            index = frame["index"].get(moment)
            if index is not None:
                active.append((symbol, frame, index))

        # Exits first so selling frees cash for entries at the same timestamp.
        for symbol, frame, index in active:
            bar = frame["bars"][index]
            if symbol not in positions:
                continue
            item = positions[symbol]
            held_minutes = (moment - item["entry_ts"]).total_seconds() / 60.0
            if pending.get(symbol) == "sell" and index > item["entry_index"]:
                blocked = held_minutes < float(effective["min_hold_minutes"])
                if not blocked and float(effective["exit_confirmation_spread_pct"]) > 0:
                    blocked = not _exit_confirmed(
                        frame, index, float(effective["exit_confirmation_spread_pct"]))
                if not blocked:
                    close(symbol, bar["open"], "signal", moment)
                    pending.pop(symbol, None)
                    continue
                # Keep the sell pending so a confirmed reversal can exit on a later bar.
            remaining = _minutes_to_close(moment)
            if remaining <= float(effective["intraday_flatten_minutes"]):
                close(symbol, bar["open"], "eod_flatten", moment)
                pending.pop(symbol, None)
                continue
            if bar["open"] <= item["stop_price"]:
                close(symbol, bar["open"], item["stop_reason"], moment)
                pending.pop(symbol, None)
                continue
            if bar["open"] >= item["target_price"]:
                close(symbol, item["target_price"], "take_profit", moment)
                pending.pop(symbol, None)
                continue
            if bar["low"] <= item["stop_price"]:
                close(symbol, item["stop_price"], item["stop_reason"], moment)
                pending.pop(symbol, None)
                continue
            if bar["high"] >= item["target_price"]:
                close(symbol, item["target_price"], "take_profit", moment)
                pending.pop(symbol, None)
                continue
            trailing = float(effective["trailing_stop_pct"])
            if trailing > 0:
                # Ratchet from prior bars only, so this bar's high cannot set the
                # stop that this same bar's low is tested against.
                item["high_water"] = max(item["high_water"], bar["high"])
                ratcheted = round(item["high_water"] * (1.0 - trailing), 2)
                if ratcheted > item["stop_price"]:
                    item["stop_price"] = ratcheted
                    item["stop_reason"] = "trailing_stop"

        # Entries from the previous bar's signal. When several symbols queued a
        # buy at the same bar and slots are scarce, ranking decides who gets one.
        candidates = [
            (pending_scores.get(symbol, 0.0), symbol, frame, index)
            for symbol, frame, index in active
            if pending.get(symbol) == "buy"
        ]
        for _, symbol, frame, index in ordered_candidates(candidates, ranking):
            bar = frame["bars"][index]
            price = bar["open"]
            if entry_fill == "passive_limit":
                limit = pending_limits.get(symbol)
                if limit is None:
                    pending.pop(symbol, None)
                    pending_scores.pop(symbol, None)
                    continue
                if bar["open"] <= limit:
                    price = bar["open"]
                elif bar["low"] <= limit:
                    price = limit
                else:
                    age = pending_age.get(symbol, 0) + 1
                    pending_age[symbol] = age
                    if age >= int(effective["passive_timeout_bars"]):
                        pending.pop(symbol, None)
                        pending_scores.pop(symbol, None)
                        pending_limits.pop(symbol, None)
                        pending_age.pop(symbol, None)
                    continue
                pending_limits.pop(symbol, None)
                pending_age.pop(symbol, None)
            pending.pop(symbol, None)
            pending_scores.pop(symbol, None)
            event_stop = pending_stops.pop(symbol, None)
            if symbol in positions:
                continue
            if price <= 0:
                continue
            since_open = _minutes_since_open(moment)
            remaining = _minutes_to_close(moment)
            # The gap premise is defined at the open, so the post-open guard
            # would otherwise reject every session's first bar.
            if (premise != "gap_up"
                    and since_open < float(effective["intraday_entry_start_minutes"])):
                continue
            if remaining <= max(float(effective["intraday_entry_cutoff_minutes"]),
                                float(effective["intraday_flatten_minutes"])):
                continue
            if regime_enabled and not _regime_allows(
                    regime_days, regime_above, moment.date()):
                continue
            if universe_by_session is not None:
                allowed = universe_by_session.get(moment.date())
                if allowed is not None and symbol not in allowed:
                    continue
            if len(positions) >= int(effective["max_open_positions"]):
                continue
            equity = cash + position_value()
            stop_pct = stop_percentage(
                float(effective["stop_loss_pct"]),
                float(effective.get("stop_atr_multiple") or 0.0),
                frame["atr"][index])
            target_pct = max(float(effective["take_profit_pct"]), stop_pct * 2.0)
            if premise == "mean_reversion":
                stop_pct = float(effective["mr_stop_pct"])
                target_pct = float(effective["mr_target_pct"])
            if event_stop is not None and price > event_stop:
                # Opening-range breakouts stop at the range low, but never wider
                # than the configured stop distance.
                stop_pct = min(max((price - event_stop) / price, 0.003), stop_pct)
                target_pct = max(float(effective["take_profit_pct"]), stop_pct * 2.0)
            per_share_risk = max(price * stop_pct, 0.01)
            risk_budget = equity * float(effective["max_trade_risk_pct"])
            groups = exposure_by()
            available = min(
                equity * pool_weight - groups["pool"],
                cash,
                equity * float(effective["max_symbol_exposure_pct"]),
                equity * float(effective["max_sector_exposure_pct"])
                - groups[f"sector:{sectors.get(symbol, 'unclassified')}"],
            )
            if available <= 0:
                continue
            risk_room = (equity * float(effective["max_portfolio_open_risk_pct"])
                         - open_risk())
            if bool(effective["fractional_shares"]):
                # Fractional sizing keeps every cap proportional to equity, so the
                # trade set and percentage returns do not depend on the capital base.
                qty = min(
                    risk_budget / per_share_risk,
                    available / price,
                    max(risk_room, 0.0) / per_share_risk,
                )
                qty = round(qty, 4)
            else:
                qty = min(
                    math.floor(risk_budget / per_share_risk),
                    math.floor(available / price),
                    int(effective["max_shares_per_order"])
                    or math.floor(available / price),
                )
                qty = min(qty, math.floor(max(risk_room, 0.0) / per_share_risk))
            if qty <= 0:
                continue
            notional = qty * price
            cost = notional * cost_rate
            if notional + cost > cash:
                continue
            cash -= notional + cost
            turnover += notional
            total_cost += cost
            cost_events.append((moment, cost))
            turnover_events.append((moment, notional))
            positions[symbol] = {
                "qty": qty,
                "entry_price": price,
                "stop_price": max(round(price * (1 - stop_pct), 2), 0.01),
                "target_price": max(round(price * (1 + target_pct), 2), 0.01),
                "stop_reason": "stop",
                "high_water": price,
                "entry_ts": moment,
                "entry_index": index,
                "sector": sectors.get(symbol, "unclassified"),
            }

        # Evaluate signals at the close and queue execution for the next bar.
        period_returns = []
        for symbol, frame, index in active:
            bar = frame["bars"][index]
            previous_close = last_close.get(symbol)
            if previous_close and previous_close > 0:
                period_returns.append(bar["close"] / previous_close - 1.0)
            last_close[symbol] = bar["close"]
            if premise == "opening_range_breakout":
                if frame["orb_entry"][index] and symbol not in positions:
                    pending[symbol] = "buy"
                    pending_scores[symbol] = 0.0
                    pending_stops[symbol] = frame["orb_stops"][index]
                continue
            if premise == "gap_up":
                if frame["gap_entry"][index] and symbol not in positions:
                    pending[symbol] = "buy"
                    pending_scores[symbol] = 0.0
                continue
            if premise == "mean_reversion":
                vwap = frame["vwap"][index]
                if frame["mr_entry"][index] and symbol not in positions and vwap:
                    pending[symbol] = "buy"
                    pending_scores[symbol] = (vwap - bar["close"]) / vwap
                continue
            above = frame["above"][index]
            if above is None:
                continue
            previous = frame["above"][index - 1] if index else None
            if previous is None:
                continue
            if above and not previous:
                if not frame["confirmed"][index]:
                    continue
                if rs_back and not relative_strength_ok(
                        frame, index, rs_back, benchmark_returns):
                    continue
                pending[symbol] = "buy"
                pending_limits[symbol] = bar["close"] * (1.0 - float(
                    effective["passive_offset_pct"]))
                pending_scores[symbol] = signal_score(
                    frame["fast"][index], frame["slow"][index], ranking,
                    rsi([bar["close"] for bar in frame["bars"][:index + 1]][
                        -int(effective["slow_bars"]):]))
            elif not above and previous:
                # Holding filters are applied when the pending sell is executed so
                # the exit can retry on later bars instead of being lost.
                if exit_style == "signal":
                    pending[symbol] = "sell"

        invested = position_value()
        equity = cash + invested
        prior_exposure = exposures[-1] if exposures else 0.0
        strategy_return = (
            equity / equity_points[-1][1] - 1.0
            if equity_points and equity_points[-1][1] > 0 else 0.0)
        universe_return = (sum(period_returns) / len(period_returns)
                           if period_returns else 0.0)
        excess_points.append(
            (moment, strategy_return - universe_return * prior_exposure))
        equity_points.append((moment, equity))
        exposures.append(invested / equity if equity else 0.0)

    final_equity = cash + position_value()
    confidence = float((validation or {}).get("confidence", 0.95))
    block_size = int((validation or {}).get("block_size", 5))
    samples = int((validation or {}).get("samples", 2000))
    seed = int((validation or {}).get("seed", 7))
    trials = max(1, int((validation or {}).get("trials", 1)))

    def metrics_for(equity_segment, exposure_segment, segment_trades,
                    segment_cost, segment_turnover):
        result = _metrics(equity_segment, exposure_segment, segment_trades,
                          segment_turnover, segment_cost)
        result.update(_trade_summary(segment_trades))
        result["closed_trades"] = len(segment_trades)
        return result

    def significance_for(segment_trades):
        values = [trade["net_return_pct"] for trade in segment_trades]
        return significance_summary(
            values, confidence=confidence, block_size=block_size,
            samples=samples, seed=seed, trials=trials)

    def benchmark_for(start_ts, end_ts):
        values = []
        for frame in frames.values():
            bars = [bar for bar in frame["bars"]
                    if bar["ts"] >= start_ts and (end_ts is None or bar["ts"] < end_ts)]
            if len(bars) >= 2 and bars[0]["close"] > 0:
                values.append(bars[-1]["close"] / bars[0]["close"] - 1.0)
        return sum(values) / len(values) * 100 if values else None

    def benchmark_relative_for(start_ts, end_ts):
        # Aggregate minute excess to daily excess so the bootstrap runs on a
        # session-level series rather than tens of thousands of minute steps.
        buckets: dict[date, float] = defaultdict(float)
        for moment, value in excess_points:
            if moment < start_ts or (end_ts is not None and moment >= end_ts):
                continue
            buckets[moment.astimezone(NY).date()] += value
        values = [buckets[key] for key in sorted(buckets)]
        if not values:
            return {"basis": "daily excess return", "granularity": "day",
                    "periods": 0, "mean_excess_pct": None, "ci_low_pct": None,
                    "ci_high_pct": None, "ci_above_zero": False,
                    "minimum_detectable_edge_pct": None}
        summary = significance_summary(
            values, confidence=confidence, block_size=block_size,
            samples=samples, seed=seed, trials=trials)

        def pct(key):
            value = summary.get(key)
            return value * 100 if value is not None else None

        return {
            "basis": ("daily strategy return minus equal-weight universe return "
                      "times the prior period's exposure"),
            "granularity": "day",
            "periods": len(values),
            "mean_excess_pct": pct("mean"),
            "ci_low_pct": pct("ci_low"),
            "ci_high_pct": pct("ci_high"),
            "ci_above_zero": summary["ci_above_zero"],
            "minimum_detectable_edge_pct": pct("minimum_detectable_edge"),
        }

    metrics = metrics_for(equity_points, exposures, trades, total_cost, turnover)
    significance = significance_for(trades)
    reasons = defaultdict(int)
    for trade in trades:
        reasons[trade["exit_reason"]] += 1
    benchmark_return = benchmark_for(timestamps[0], None)
    average_exposure = metrics.get("average_exposure_pct")
    benchmark_at_exposure = (
        benchmark_return * average_exposure / 100.0
        if benchmark_return is not None and average_exposure is not None else None)

    def segment(start_ts, end_ts, equity_segment, exposure_segment):
        segment_trades = [
            trade for trade in trades
            if start_ts <= _as_datetime(trade["exit_ts"])
            and (end_ts is None or _as_datetime(trade["exit_ts"]) < end_ts)
        ]
        segment_cost = sum(
            value for moment, value in cost_events
            if moment >= start_ts and (end_ts is None or moment < end_ts))
        segment_turnover = sum(
            value for moment, value in turnover_events
            if moment >= start_ts and (end_ts is None or moment < end_ts))
        segment_metrics = metrics_for(
            equity_segment, exposure_segment, segment_trades,
            segment_cost, segment_turnover)
        segment_benchmark = benchmark_for(start_ts, end_ts)
        exposure = segment_metrics.get("average_exposure_pct")
        at_exposure = (
            segment_benchmark * exposure / 100.0
            if segment_benchmark is not None and exposure is not None else None)
        return {
            "timestamps": len(equity_segment),
            "trades": len(segment_trades),
            "equity": {
                "starting": equity_segment[0][1] if equity_segment else None,
                "final": equity_segment[-1][1] if equity_segment else None,
            },
            "metrics": segment_metrics,
            "significance": significance_for(segment_trades),
            "benchmark": {
                "return_pct": segment_benchmark,
                "return_at_average_exposure_pct": at_exposure,
                "excess_return_at_exposure_pct": (
                    segment_metrics["total_return_pct"] - at_exposure
                    if segment_metrics.get("total_return_pct") is not None
                    and at_exposure is not None else None),
            },
            "benchmark_relative": benchmark_relative_for(start_ts, end_ts),
        }

    split_fraction = float(effective["split_fraction"])
    if split_fraction >= 1.0:
        # A holdout run is entirely out-of-sample: no warmup segment is scored.
        split_index = 0
    else:
        split_index = min(max(int(len(timestamps) * split_fraction), 1),
                          len(timestamps) - 1)
    boundary = timestamps[split_index]
    in_sample = segment(timestamps[0], boundary,
                        equity_points[:split_index + 1], exposures[:split_index + 1])
    out_of_sample = segment(boundary, None,
                            equity_points[split_index:], exposures[split_index:])

    return {
        "status": "ok",
        "simulation": "portfolio-intraday-v1",
        "config": effective,
        "period": {
            "symbols": len(frames),
            "bars": sum(len(frame["bars"]) for frame in frames.values()),
            "first_timestamp": timestamps[0].isoformat(),
            "last_timestamp": timestamps[-1].isoformat(),
        },
        "split_fraction": split_fraction,
        "in_sample": in_sample,
        "out_of_sample": out_of_sample,
        "equity": {
            "starting": float(effective["starting_equity"]),
            "final": final_equity,
        },
        "metrics": metrics,
        "exit_reasons": dict(sorted(reasons.items())),
        "significance": significance,
        "benchmark": {
            "basis": "equal_weight_buy_and_hold",
            "return_pct": benchmark_return,
            "return_at_average_exposure_pct": benchmark_at_exposure,
            "excess_return_at_exposure_pct": (
                metrics["total_return_pct"] - benchmark_at_exposure
                if metrics.get("total_return_pct") is not None
                and benchmark_at_exposure is not None else None),
            "note": (
                "Equal-weight first-to-last close of the simulated symbols; not SPY. "
                "The exposure-matched figure scales that return by the strategy's average "
                "invested share, so a mostly-cash run is not credited with avoiding a "
                "market decline."
            ),
        },
        "benchmark_relative": benchmark_relative_for(timestamps[0], None),
        "trades": trades[-500:],
        "limitations": [
            "One long position per symbol; partial fills and market impact are not modelled.",
            "OHLC cannot reveal intrabar ordering; a bar touching stop and target is treated as a stop.",
            "Costs are a per-side estimate covering spread, slippage, and fees.",
            "Only the intraday intraday pool is simulated; swing and core daily strategies are excluded.",
            "Universe membership is taken as fixed over the window; delisted or added symbols are not modelled.",
            "The in-sample/out-of-sample split is one chronological cut of a "
            "continuous simulation; out-of-sample equity starts at the boundary "
            "value and open positions carry across.",
        ],
    }
