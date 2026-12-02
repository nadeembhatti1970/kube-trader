import json
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from app.settings import get_settings
from app.validation import VALIDATION_SCHEME_VERSION


def connect():
    return psycopg.connect(get_settings().postgres_dsn, row_factory=dict_row)


def init_db():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS bars (
              symbol TEXT NOT NULL, ts TIMESTAMPTZ NOT NULL, open DOUBLE PRECISION NOT NULL,
              high DOUBLE PRECISION NOT NULL, low DOUBLE PRECISION NOT NULL,
              close DOUBLE PRECISION NOT NULL, volume BIGINT NOT NULL,
              PRIMARY KEY (symbol, ts)
            );
            CREATE INDEX IF NOT EXISTS bars_symbol_ts ON bars(symbol, ts DESC);
            CREATE TABLE IF NOT EXISTS strategy_state (
              symbol TEXT PRIMARY KEY, above_sma BOOLEAN NOT NULL DEFAULT FALSE
            );
            CREATE TABLE IF NOT EXISTS horizon_strategy_state (
              symbol TEXT NOT NULL, pool TEXT NOT NULL, above_trend BOOLEAN NOT NULL,
              last_bar_date DATE NOT NULL, PRIMARY KEY (symbol, pool)
            );
            CREATE TABLE IF NOT EXISTS backtest_metrics (
              symbol TEXT PRIMARY KEY, as_of TIMESTAMPTZ NOT NULL,
              bars INTEGER NOT NULL, total_return DOUBLE PRECISION NOT NULL,
              max_drawdown DOUBLE PRECISION NOT NULL, sharpe DOUBLE PRECISION NOT NULL,
              model_config JSONB NOT NULL DEFAULT '{}'
            );
            ALTER TABLE backtest_metrics ADD COLUMN IF NOT EXISTS model_config JSONB
              NOT NULL DEFAULT '{}';
            CREATE TABLE IF NOT EXISTS strategy_validation (
              config_hash TEXT PRIMARY KEY, strategy TEXT NOT NULL,
              config JSONB NOT NULL, evaluated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              out_of_sample_trades INTEGER NOT NULL,
              mean_net_return_pct DOUBLE PRECISION,
              ci_low DOUBLE PRECISION, ci_high DOUBLE PRECISION,
              validated BOOLEAN NOT NULL, report JSONB NOT NULL,
              scheme_version INTEGER NOT NULL DEFAULT 1
            );
            ALTER TABLE strategy_validation ADD COLUMN IF NOT EXISTS
              scheme_version INTEGER NOT NULL DEFAULT 1;
            CREATE TABLE IF NOT EXISTS daily_bars (
              symbol TEXT NOT NULL, day DATE NOT NULL,
              open DOUBLE PRECISION NOT NULL, high DOUBLE PRECISION NOT NULL,
              low DOUBLE PRECISION NOT NULL, close DOUBLE PRECISION NOT NULL,
              volume BIGINT NOT NULL, PRIMARY KEY (symbol, day)
            );
            CREATE INDEX IF NOT EXISTS daily_bars_symbol_day
              ON daily_bars(symbol, day DESC);
            CREATE TABLE IF NOT EXISTS position_assignments (
              symbol TEXT PRIMARY KEY, pool TEXT NOT NULL, note TEXT,
              assigned_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS risk_state (
              id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id), session_date DATE NOT NULL,
              starting_equity DOUBLE PRECISION NOT NULL, halted BOOLEAN NOT NULL DEFAULT FALSE,
              reason TEXT
            );
            CREATE TABLE IF NOT EXISTS orders (
              client_order_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL, symbol TEXT NOT NULL,
              side TEXT NOT NULL, qty DOUBLE PRECISION NOT NULL, pool TEXT NOT NULL,
              broker_order_id TEXT, status TEXT NOT NULL, stop_loss_pct DOUBLE PRECISION,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              parent_broker_order_id TEXT, signal_timestamp TIMESTAMPTZ,
              reference_price DOUBLE PRECISION, submitted_at TIMESTAMPTZ, filled_at TIMESTAMPTZ,
              filled_qty DOUBLE PRECISION, filled_avg_price DOUBLE PRECISION,
              reference_timestamp TIMESTAMPTZ, order_type TEXT, fees DOUBLE PRECISION,
              strategy_config JSONB
            );
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS stop_loss_pct DOUBLE PRECISION;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS parent_broker_order_id TEXT;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS signal_timestamp TIMESTAMPTZ;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reference_price DOUBLE PRECISION;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_at TIMESTAMPTZ;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_qty DOUBLE PRECISION;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS filled_avg_price DOUBLE PRECISION;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS reference_timestamp TIMESTAMPTZ;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type TEXT;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS fees DOUBLE PRECISION;
            ALTER TABLE orders ADD COLUMN IF NOT EXISTS strategy_config JSONB;
            CREATE TABLE IF NOT EXISTS broker_order_types (
              broker_order_id TEXT PRIMARY KEY, order_type TEXT NOT NULL,
              fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS broker_order_metadata (
              broker_order_id TEXT PRIMARY KEY, client_order_id TEXT,
              parent_broker_order_id TEXT, symbol TEXT, side TEXT, order_type TEXT,
              captured_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE INDEX IF NOT EXISTS broker_order_metadata_parent
              ON broker_order_metadata(parent_broker_order_id);
            CREATE TABLE IF NOT EXISTS account_snapshots (
              captured_at TIMESTAMPTZ PRIMARY KEY, equity DOUBLE PRECISION NOT NULL,
              buying_power DOUBLE PRECISION NOT NULL, positions JSONB NOT NULL,
              reconciliation JSONB NOT NULL, alpaca_account JSONB NOT NULL DEFAULT '{}',
              open_orders JSONB NOT NULL DEFAULT '[]', orders JSONB NOT NULL DEFAULT '[]',
              trading_mode TEXT
            );
            ALTER TABLE account_snapshots ADD COLUMN IF NOT EXISTS alpaca_account JSONB
              NOT NULL DEFAULT '{}';
            ALTER TABLE account_snapshots ADD COLUMN IF NOT EXISTS open_orders JSONB
              NOT NULL DEFAULT '[]';
            ALTER TABLE account_snapshots ADD COLUMN IF NOT EXISTS orders JSONB
              NOT NULL DEFAULT '[]';
            ALTER TABLE account_snapshots ADD COLUMN IF NOT EXISTS trading_mode TEXT;
            CREATE TABLE IF NOT EXISTS broker_activities (
              activity_id TEXT PRIMARY KEY, activity_type TEXT NOT NULL,
              activity_at TIMESTAMPTZ, order_id TEXT, symbol TEXT, side TEXT,
              qty DOUBLE PRECISION, price DOUBLE PRECISION, net_amount DOUBLE PRECISION,
              fees DOUBLE PRECISION,
              raw JSONB NOT NULL
            );
            ALTER TABLE broker_activities ADD COLUMN IF NOT EXISTS fees DOUBLE PRECISION;
            CREATE INDEX IF NOT EXISTS broker_activities_type_time
              ON broker_activities(activity_type, activity_at DESC);
            CREATE INDEX IF NOT EXISTS broker_activities_order
              ON broker_activities(order_id);
            CREATE TABLE IF NOT EXISTS broker_activity_sync (
              activity_type TEXT PRIMARY KEY, last_attempt_at TIMESTAMPTZ,
              last_success_at TIMESTAMPTZ, last_synced_at TIMESTAMPTZ,
              last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS extended_hours_samples (
              sampled_at TIMESTAMPTZ NOT NULL, session TEXT NOT NULL, symbol TEXT NOT NULL,
              feed TEXT NOT NULL, overnight_tradable BOOLEAN, overnight_halted BOOLEAN,
              bid DOUBLE PRECISION, ask DOUBLE PRECISION,
              bid_size DOUBLE PRECISION, ask_size DOUBLE PRECISION,
              spread_bps DOUBLE PRECISION, quote_ts TIMESTAMPTZ,
              PRIMARY KEY (sampled_at, symbol)
            );
            CREATE TABLE IF NOT EXISTS universe_screen (
              symbol TEXT PRIMARY KEY, checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              price DOUBLE PRECISION, avg_dollar_volume DOUBLE PRECISION,
              selected BOOLEAN NOT NULL, reason TEXT NOT NULL
            );
        """)


def record_bar(bar: dict):
    with connect() as db:
        db.execute("""
            INSERT INTO bars(symbol, ts, open, high, low, close, volume)
            VALUES (%(symbol)s, %(ts)s, %(open)s, %(high)s, %(low)s, %(close)s, %(volume)s)
            ON CONFLICT(symbol, ts) DO UPDATE SET
              open=excluded.open, high=excluded.high, low=excluded.low,
              close=excluded.close, volume=excluded.volume
        """, bar)


def save_bars(bars: list[dict], batch_size: int = 5000) -> int:
    """Bulk insert/update historical bars.

    Used by the research backfill only. It writes to PostgreSQL and never publishes
    to the live ``market.bars`` stream, so history cannot trigger live signals.
    """
    if not bars:
        return 0
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    saved = 0
    with connect() as db:
        cursor = db.cursor()
        for start in range(0, len(bars), batch_size):
            chunk = bars[start:start + batch_size]
            cursor.executemany("""
                INSERT INTO bars(symbol, ts, open, high, low, close, volume)
                VALUES (%(symbol)s, %(ts)s, %(open)s, %(high)s, %(low)s,
                        %(close)s, %(volume)s)
                ON CONFLICT(symbol, ts) DO UPDATE SET
                  open=excluded.open, high=excluded.high, low=excluded.low,
                  close=excluded.close, volume=excluded.volume
            """, chunk)
            saved += len(chunk)
    return saved


def save_daily_bars(bars: list[dict], batch_size: int = 5000) -> int:
    """Bulk insert/update daily bars used by the swing and core research simulator."""
    if not bars:
        return 0
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    saved = 0
    with connect() as db:
        cursor = db.cursor()
        for start in range(0, len(bars), batch_size):
            chunk = bars[start:start + batch_size]
            cursor.executemany("""
                INSERT INTO daily_bars(symbol, day, open, high, low, close, volume)
                VALUES (%(symbol)s, %(day)s, %(open)s, %(high)s, %(low)s,
                        %(close)s, %(volume)s)
                ON CONFLICT(symbol, day) DO UPDATE SET
                  open=excluded.open, high=excluded.high, low=excluded.low,
                  close=excluded.close, volume=excluded.volume
            """, chunk)
            saved += len(chunk)
    return saved


def recent_daily_bars(symbol: str, limit: int) -> list[dict]:
    with connect() as db:
        rows = db.execute("""
          SELECT day, open, high, low, close, volume FROM daily_bars
          WHERE symbol=%s ORDER BY day DESC LIMIT %s
        """, (symbol, limit)).fetchall()
    return [{
        "time": row["day"].isoformat(),
        "open": float(row["open"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": float(row["close"]),
        "volume": int(row["volume"]),
    } for row in reversed(rows)]


def recent_closes(symbol: str, limit: int) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT ts, close FROM bars WHERE symbol=%s ORDER BY ts DESC LIMIT %s",
            (symbol, limit),
        ).fetchall()
    return list(reversed(rows))


def recent_bars(symbol: str, limit: int) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT ts, open, high, low, close FROM bars "
            "WHERE symbol=%s ORDER BY ts DESC LIMIT %s",
            (symbol, limit),
        ).fetchall()
    return list(reversed(rows))


def symbol_session_bar_count(symbol: str) -> int:
    """Regular-session minute bars recorded for a symbol in the current session."""
    with connect() as db:
        row = db.execute("""
          SELECT count(*) AS bars FROM bars
          WHERE symbol=%s
            AND (ts AT TIME ZONE 'America/New_York')::date
                = (now() AT TIME ZONE 'America/New_York')::date
        """, (symbol.upper(),)).fetchone()
    return int(row["bars"]) if row else 0


def minute_bar_coverage(days: int = 7, expected_bars: int = 390,
                        minimum_pct: float = 80.0, limit: int = 20) -> dict:
    """Regular-session minute-bar completeness per symbol and session.

    A thin feed such as IEX can omit minutes, which silently stretches an
    SMA measured in bars over more wall-clock time than the configuration implies.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    if expected_bars < 1:
        raise ValueError("expected_bars must be at least 1")
    with connect() as db:
        rows = db.execute("""
          SELECT symbol,
                 (ts AT TIME ZONE 'America/New_York')::date AS session_date,
                 count(*) AS bars
          FROM bars
          WHERE ts >= now() - make_interval(days => %s)
          GROUP BY 1, 2
        """, (days,)).fetchall()
    sessions = []
    for row in rows:
        session_date = row["session_date"]
        if session_date.weekday() >= 5:
            continue
        coverage = round(100.0 * float(row["bars"]) / expected_bars, 1)
        sessions.append({
            "symbol": row["symbol"],
            "session_date": (session_date.isoformat()
                             if hasattr(session_date, "isoformat") else str(session_date)),
            "bars": int(row["bars"]),
            "coverage_pct": coverage,
        })
    coverages = sorted(item["coverage_pct"] for item in sessions)
    below = sorted(
        (item for item in sessions if item["coverage_pct"] < minimum_pct),
        key=lambda item: (item["coverage_pct"], item["symbol"], item["session_date"]),
    )
    median = None
    if coverages:
        middle = len(coverages) // 2
        median = (coverages[middle] if len(coverages) % 2
                  else round((coverages[middle - 1] + coverages[middle]) / 2, 1))
    return {
        "window_days": days,
        "expected_regular_session_bars": expected_bars,
        "minimum_coverage_pct": minimum_pct,
        "symbol_sessions_observed": len(sessions),
        "symbols_observed": len({item["symbol"] for item in sessions}),
        "median_coverage_pct": median,
        "lowest_coverage_pct": coverages[0] if coverages else None,
        "sessions_below_threshold": len(below),
        "all_sessions_meet_threshold": not below,
        "below_threshold": below[:limit],
    }


def strategy_is_above(symbol: str) -> bool:
    with connect() as db:
        row = db.execute("SELECT above_sma FROM strategy_state WHERE symbol=%s", (symbol,)).fetchone()
    return bool(row and row["above_sma"])


def save_strategy_state(symbol: str, above: bool):
    with connect() as db:
        db.execute("""
          INSERT INTO strategy_state(symbol, above_sma) VALUES (%s, %s)
          ON CONFLICT(symbol) DO UPDATE SET above_sma=excluded.above_sma
        """, (symbol, above))


def horizon_strategy_state(symbol: str, pool: str):
    with connect() as db:
        return db.execute(
            "SELECT above_trend, last_bar_date FROM horizon_strategy_state WHERE symbol=%s AND pool=%s",
            (symbol, pool),
        ).fetchone()


def save_horizon_strategy_state(symbol: str, pool: str, above: bool, bar_date):
    with connect() as db:
        db.execute("""
          INSERT INTO horizon_strategy_state(symbol, pool, above_trend, last_bar_date)
          VALUES (%s, %s, %s, %s)
          ON CONFLICT(symbol, pool) DO UPDATE SET above_trend=excluded.above_trend,
            last_bar_date=excluded.last_bar_date
        """, (symbol, pool, above, bar_date))


def save_backtest(symbol: str, metrics: dict, model_config: dict | None = None):
    with connect() as db:
        db.execute("""
          INSERT INTO backtest_metrics(symbol, as_of, bars, total_return, max_drawdown, sharpe,
                                       model_config)
          VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
          ON CONFLICT(symbol) DO UPDATE SET as_of=excluded.as_of, bars=excluded.bars,
            total_return=excluded.total_return, max_drawdown=excluded.max_drawdown,
            sharpe=excluded.sharpe, model_config=excluded.model_config
        """, (symbol, datetime.now(timezone.utc), metrics["bars"], metrics["total_return"],
              metrics["max_drawdown"], metrics["sharpe"],
              json.dumps(model_config or {})))


def reserve_order(client_order_id: str, signal_id: str, symbol: str, qty: float,
                  pool: str, stop_loss_pct: float, signal_timestamp: datetime,
                  reference_price: float, strategy_config: dict | None = None) -> bool:
    with connect() as db:
        result = db.execute("""
          INSERT INTO orders(client_order_id, signal_id, symbol, side, qty, pool, status,
                             stop_loss_pct, signal_timestamp, reference_price,
                             reference_timestamp, order_type, strategy_config)
          VALUES (%s, %s, %s, 'buy', %s, %s, 'pending', %s, %s, %s, %s, 'market', %s::jsonb)
          ON CONFLICT(client_order_id) DO NOTHING
        """, (client_order_id, signal_id, symbol, qty, pool, stop_loss_pct,
              signal_timestamp, reference_price, signal_timestamp,
              json.dumps(strategy_config) if strategy_config is not None else None))
        return result.rowcount == 1


def update_order(client_order_id: str, broker_id: str | None, status: str,
                 submitted_at: datetime | None = None, filled_at: datetime | None = None,
                 filled_qty: float | None = None,
                 filled_avg_price: float | None = None,
                 order_type: str | None = None, fees: float | None = None):
    with connect() as db:
        db.execute("""
          UPDATE orders SET broker_order_id=COALESCE(%s, broker_order_id), status=%s,
            submitted_at=COALESCE(%s, submitted_at), filled_at=COALESCE(%s, filled_at),
            filled_qty=COALESCE(%s, filled_qty),
            filled_avg_price=COALESCE(%s, filled_avg_price),
            order_type=COALESCE(%s, order_type), fees=COALESCE(%s, fees)
          WHERE client_order_id=%s
        """, (broker_id, status, submitted_at, filled_at, filled_qty, filled_avg_price,
              order_type, fees, client_order_id))


def sync_managed_orders(orders: list[dict]):
    if not orders:
        return
    records = [
        {
            **order,
            "strategy_config": (json.dumps(order["strategy_config"])
                                if order.get("strategy_config") is not None else None),
        }
        for order in orders
    ]
    with connect() as db:
        db.cursor().executemany("""
          INSERT INTO orders(client_order_id, signal_id, symbol, side, qty, pool, broker_order_id,
                             status, parent_broker_order_id, signal_timestamp, reference_price,
                             submitted_at, filled_at, filled_qty, filled_avg_price,
                             reference_timestamp, order_type, fees, strategy_config)
          VALUES (%(client_order_id)s, %(signal_id)s, %(symbol)s, %(side)s, %(qty)s, %(pool)s,
                  %(broker_order_id)s, %(status)s, %(parent_broker_order_id)s,
                  %(signal_timestamp)s, %(reference_price)s, %(submitted_at)s,
                  %(filled_at)s, %(filled_qty)s, %(filled_avg_price)s,
                  %(reference_timestamp)s, %(order_type)s, %(fees)s,
                  %(strategy_config)s::jsonb)
          ON CONFLICT(client_order_id) DO UPDATE SET
            broker_order_id=excluded.broker_order_id, status=excluded.status,
            parent_broker_order_id=COALESCE(excluded.parent_broker_order_id,
                                            orders.parent_broker_order_id),
            signal_timestamp=COALESCE(excluded.signal_timestamp, orders.signal_timestamp),
            reference_price=COALESCE(excluded.reference_price, orders.reference_price),
            submitted_at=COALESCE(excluded.submitted_at, orders.submitted_at),
            filled_at=COALESCE(excluded.filled_at, orders.filled_at),
            filled_qty=COALESCE(excluded.filled_qty, orders.filled_qty),
            filled_avg_price=COALESCE(excluded.filled_avg_price, orders.filled_avg_price),
            reference_timestamp=COALESCE(excluded.reference_timestamp,
                                         orders.reference_timestamp),
            order_type=COALESCE(excluded.order_type, orders.order_type),
            fees=COALESCE(excluded.fees, orders.fees),
            strategy_config=COALESCE(excluded.strategy_config, orders.strategy_config)
        """, records)


def managed_order_roots(limit: int = 5000) -> list[dict]:
    with connect() as db:
        return db.execute("""
          SELECT client_order_id, broker_order_id, signal_id, symbol, pool, status,
                 signal_timestamp, reference_price, reference_timestamp, strategy_config
          FROM orders
          WHERE parent_broker_order_id IS NULL
          ORDER BY created_at DESC LIMIT %s
        """, (limit,)).fetchall()


def managed_orders(limit: int = 3000) -> list[dict]:
    with connect() as db:
        return db.execute("""
          SELECT client_order_id, broker_order_id, signal_id, symbol, side, pool, status,
                 filled_qty, filled_avg_price, order_type, fees
          FROM orders ORDER BY created_at DESC LIMIT %s
        """, (limit,)).fetchall()


def orders_missing_fill_data(limit: int = 50) -> list[str]:
    """Broker ids of orders marked filled whose fill quantity or price was never stored."""
    with connect() as db:
        rows = db.execute("""
          SELECT broker_order_id FROM orders
          WHERE status = 'filled' AND broker_order_id IS NOT NULL
            AND (filled_qty IS NULL OR filled_avg_price IS NULL)
          ORDER BY created_at DESC LIMIT %s
        """, (limit,)).fetchall()
    return [row["broker_order_id"] for row in rows]


def fill_order_ids_missing_type(limit: int = 50) -> list[str]:
    """Broker ids of filled orders (e.g. bracket exit legs) whose order type was never stored."""
    with connect() as db:
        rows = db.execute("""
          SELECT a.order_id FROM broker_activities a
          LEFT JOIN orders o ON o.broker_order_id = a.order_id
          LEFT JOIN broker_order_types t ON t.broker_order_id = a.order_id
          WHERE a.activity_type = 'FILL' AND a.order_id IS NOT NULL
            AND o.order_type IS NULL AND t.broker_order_id IS NULL
          GROUP BY a.order_id ORDER BY MAX(a.activity_at) DESC LIMIT %s
        """, (limit,)).fetchall()
    return [row["order_id"] for row in rows]


def save_broker_order_type(broker_order_id: str, order_type: str):
    with connect() as db:
        db.execute("""
          INSERT INTO broker_order_types(broker_order_id, order_type) VALUES (%s, %s)
          ON CONFLICT(broker_order_id) DO UPDATE SET order_type=excluded.order_type,
            fetched_at=now()
        """, (broker_order_id, order_type))


def managed_fills() -> list[dict]:
    """Bot-recorded order fills plus Alpaca FILL activities for orders the bot never recorded.

    Orders with no recorded fill data (bracket exit legs, orders placed outside the bot, or bot
    orders whose fills were never stored) use Alpaca fills aggregated per order. Pool attribution
    comes only from a recorded order or its recorded parent; otherwise it remains unattributed.
    """
    with connect() as db:
        return db.execute("""
          WITH activity_fills AS (
            SELECT a.order_id, a.symbol,
                   CASE WHEN a.side LIKE 'buy%%' THEN 'buy' ELSE 'sell' END AS side,
                   SUM(a.qty) AS qty, MAX(a.activity_at) AS filled_at,
                   SUM(a.qty * a.price) / SUM(a.qty) AS avg_price,
                   CASE WHEN COUNT(a.fees) = COUNT(*) THEN SUM(a.fees) END AS fees
            FROM broker_activities a
            WHERE a.activity_type = 'FILL' AND a.order_id IS NOT NULL AND a.qty > 0
              AND a.price IS NOT NULL AND a.symbol IS NOT NULL
              AND a.side IN ('buy', 'sell', 'sell_short', 'buy_to_cover')
            GROUP BY a.order_id, a.symbol, 3
          ), broker_only AS (
            SELECT COALESCE(o.client_order_id, m.client_order_id,
                            'broker-' || f.order_id) AS client_order_id,
                   f.order_id AS broker_order_id,
                   COALESCE(o.signal_id, parent_order.signal_id) AS signal_id,
                   f.symbol, f.side,
                   COALESCE(o.pool, parent_order.pool, 'unattributed') AS pool, f.qty,
                   o.signal_timestamp, o.reference_price, o.submitted_at, f.filled_at,
                   f.qty AS filled_qty, f.avg_price AS filled_avg_price,
                   o.reference_timestamp,
                   COALESCE(o.order_type, t.order_type, m.order_type) AS order_type,
                   COALESCE(CASE WHEN o.filled_qty = f.qty THEN o.fees END,
                            f.fees) AS fees, o.strategy_config,
                   CASE
                     WHEN o.broker_order_id IS NOT NULL THEN 'managed_order_ledger'
                     WHEN parent_order.broker_order_id IS NOT NULL THEN 'managed_parent_order'
                     WHEN m.client_order_id LIKE 'kt-%' THEN 'bot_client_order_id'
                     ELSE 'unattributed'
                   END AS attribution_source,
                   'broker_activity' AS fill_source
            FROM activity_fills f
            LEFT JOIN orders o ON o.broker_order_id = f.order_id
            LEFT JOIN broker_order_types t ON t.broker_order_id = f.order_id
            LEFT JOIN broker_order_metadata m ON m.broker_order_id = f.order_id
            LEFT JOIN orders parent_order
              ON parent_order.broker_order_id = m.parent_broker_order_id
             AND parent_order.parent_broker_order_id IS NULL
            WHERE o.broker_order_id IS NULL
               OR NOT (COALESCE(o.filled_qty, 0) > 0 AND o.filled_avg_price IS NOT NULL)
          ), recorded AS (
            SELECT o.client_order_id, o.broker_order_id, o.signal_id, o.symbol, o.side,
                   o.pool, o.qty, o.signal_timestamp, o.reference_price, o.submitted_at,
                   o.filled_at, o.filled_qty, o.filled_avg_price, o.reference_timestamp,
                   o.order_type,
                   COALESCE(o.fees, CASE
                     WHEN f.qty = o.filled_qty THEN f.fees
                   END) AS fees,
                   o.strategy_config, 'managed_order_ledger' AS attribution_source,
                   'managed_order_ledger' AS fill_source
            FROM orders o
            LEFT JOIN activity_fills f ON f.order_id = o.broker_order_id
              AND f.symbol = o.symbol AND f.side = o.side
            WHERE o.filled_qty > 0 AND o.filled_avg_price IS NOT NULL
              AND o.side IN ('buy', 'sell')
          )
          SELECT * FROM (
            SELECT * FROM recorded UNION ALL SELECT * FROM broker_only
          ) combined
          ORDER BY COALESCE(filled_at, submitted_at), client_order_id
        """).fetchall()


def get_risk_state(session_date):
    with connect() as db:
        return db.execute("SELECT * FROM risk_state WHERE id=TRUE AND session_date=%s",
                          (session_date,)).fetchone()


def save_risk_state(session_date, equity: float, halted: bool, reason: str | None):
    with connect() as db:
        db.execute("""
          INSERT INTO risk_state(id, session_date, starting_equity, halted, reason)
          VALUES (TRUE, %s, %s, %s, %s)
          ON CONFLICT(id) DO UPDATE SET session_date=excluded.session_date,
            starting_equity=excluded.starting_equity, halted=excluded.halted, reason=excluded.reason
        """, (session_date, equity, halted, reason))


def save_account_snapshot(equity: float, buying_power: float, positions: list[dict], diffs: dict,
                          alpaca_account: dict | None = None,
                          open_orders: list[dict] | None = None,
                          orders: list[dict] | None = None,
                          trading_mode: str | None = None):
    with connect() as db:
        db.execute("""
          INSERT INTO account_snapshots(
            captured_at, equity, buying_power, positions, reconciliation,
            alpaca_account, open_orders, orders, trading_mode
          ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (datetime.now(timezone.utc), equity, buying_power,
              json.dumps(positions, default=str), json.dumps(diffs, default=str),
              json.dumps(alpaca_account or {}, default=str),
              json.dumps(open_orders or [], default=str), json.dumps(orders or [], default=str),
              trading_mode))


def update_latest_account_orders(orders: list[dict]):
    records = _flatten_order_metadata(orders)
    with connect() as db:
        db.execute("""
          UPDATE account_snapshots SET orders=%s
          WHERE captured_at=(SELECT captured_at FROM account_snapshots
                             ORDER BY captured_at DESC LIMIT 1)
        """, (json.dumps(orders, default=str),))
        if records:
            db.cursor().executemany("""
              INSERT INTO broker_order_metadata(
                broker_order_id, client_order_id, parent_broker_order_id,
                symbol, side, order_type, captured_at
              ) VALUES (
                %(broker_order_id)s, %(client_order_id)s, %(parent_broker_order_id)s,
                %(symbol)s, %(side)s, %(order_type)s, now()
              )
              ON CONFLICT(broker_order_id) DO UPDATE SET
                client_order_id=COALESCE(excluded.client_order_id,
                                         broker_order_metadata.client_order_id),
                parent_broker_order_id=COALESCE(excluded.parent_broker_order_id,
                                                broker_order_metadata.parent_broker_order_id),
                symbol=COALESCE(excluded.symbol, broker_order_metadata.symbol),
                side=COALESCE(excluded.side, broker_order_metadata.side),
                order_type=COALESCE(excluded.order_type, broker_order_metadata.order_type),
                captured_at=now()
            """, records)


def _flatten_order_metadata(orders: list[dict]) -> list[dict]:
    records = []

    def add(order: dict, parent_broker_order_id: str | None = None):
        broker_order_id = str(order["id"])
        parent_id = (str(order["parent_order_id"])
                     if order.get("parent_order_id") else parent_broker_order_id)
        records.append({
            "broker_order_id": broker_order_id,
            "client_order_id": order.get("client_order_id"),
            "parent_broker_order_id": parent_id,
            "symbol": order.get("symbol"),
            "side": order.get("side"),
            "order_type": order.get("order_type") or order.get("type"),
        })
        for leg in order.get("legs") or []:
            add(leg, broker_order_id)

    for order in orders:
        add(order)
    return records


def save_broker_activities(activities: list[dict]):
    if not activities:
        return
    rows = []
    for activity in activities:
        activity_at = activity.get("transaction_time") or activity.get("date")
        fee_value = activity.get("fees")
        if fee_value is None:
            fee_value = activity.get("fee")
        rows.append({
            "activity_id": activity["id"],
            "activity_type": activity["activity_type"],
            "activity_at": activity_at,
            "order_id": activity.get("order_id"),
            "symbol": activity.get("symbol"),
            "side": activity.get("side"),
            "qty": activity.get("qty"),
            "price": activity.get("price"),
            "net_amount": activity.get("net_amount"),
            "fees": float(fee_value) if fee_value is not None else None,
            "raw": json.dumps(activity),
        })
    with connect() as db:
        db.cursor().executemany("""
          INSERT INTO broker_activities(
            activity_id, activity_type, activity_at, order_id, symbol, side,
            qty, price, net_amount, fees, raw
          ) VALUES (
            %(activity_id)s, %(activity_type)s, %(activity_at)s, %(order_id)s,
            %(symbol)s, %(side)s, %(qty)s, %(price)s, %(net_amount)s, %(fees)s, %(raw)s
          )
          ON CONFLICT(activity_id) DO UPDATE SET
            activity_type=excluded.activity_type, activity_at=excluded.activity_at,
            order_id=excluded.order_id, symbol=excluded.symbol, side=excluded.side,
            qty=excluded.qty, price=excluded.price, net_amount=excluded.net_amount,
            fees=excluded.fees,
            raw=excluded.raw
        """, rows)


def update_broker_activity_sync(activity_type: str, attempted_at: datetime,
                                successful: bool, error: str | None = None):
    with connect() as db:
        db.execute("""
          INSERT INTO broker_activity_sync(
            activity_type, last_attempt_at, last_success_at, last_synced_at, last_error
          ) VALUES (%s, %s, %s, %s, %s)
          ON CONFLICT(activity_type) DO UPDATE SET
            last_attempt_at=excluded.last_attempt_at,
            last_success_at=COALESCE(excluded.last_success_at,
                                     broker_activity_sync.last_success_at),
            last_synced_at=COALESCE(excluded.last_synced_at,
                                    broker_activity_sync.last_synced_at),
            last_error=excluded.last_error
        """, (
            activity_type, attempted_at, attempted_at if successful else None,
            attempted_at if successful else None, error,
        ))


def broker_activity_sync_status() -> list[dict]:
    with connect() as db:
        return db.execute("""
          SELECT activity_type, last_attempt_at, last_success_at, last_synced_at, last_error
          FROM broker_activity_sync ORDER BY activity_type
        """).fetchall()


def broker_activity_summary() -> list[dict]:
    with connect() as db:
        return db.execute("""
          SELECT activity_type, COUNT(*) AS count, MAX(activity_at) AS latest_activity_at,
                 SUM(net_amount) AS net_amount_total, SUM(fees) AS explicit_fees_total,
                 COUNT(fees) AS activities_with_fees
          FROM broker_activities
          GROUP BY activity_type ORDER BY activity_type
        """).fetchall()


def latest_broker_activities(limit: int = 500) -> list[dict]:
    with connect() as db:
        return db.execute("""
          SELECT activity_id, activity_type, activity_at, order_id, symbol, side,
                 qty, price, net_amount, fees, raw
          FROM broker_activities
          ORDER BY activity_at DESC NULLS LAST, activity_id DESC
          LIMIT %s
        """, (limit,)).fetchall()


def account_fee_activities(lookback_days: int = 90) -> list[dict]:
    """Account-level fees grouped by UTC date.

    Alpaca reports regulatory fees as account activities without an order_id, so they
    cannot be attributed to an individual order. Reporting may allocate them pro-rata
    with an explicit estimate label, but they are never treated as per-order facts.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be at least 1")
    with connect() as db:
        rows = db.execute("""
          SELECT (activity_at AT TIME ZONE 'UTC')::date AS activity_date,
                 SUM(net_amount) AS amount, COUNT(*) AS activities
          FROM broker_activities
          WHERE activity_type = 'FEE' AND net_amount IS NOT NULL
            AND activity_at >= now() - make_interval(days => %s)
          GROUP BY 1 ORDER BY 1
        """, (lookback_days,)).fetchall()
    result = []
    for row in rows:
        activity_date = row["activity_date"]
        result.append({
            "activity_date": (activity_date.isoformat()
                              if hasattr(activity_date, "isoformat") else str(activity_date)),
            "amount": float(row["amount"] or 0.0),
            "activities": int(row["activities"] or 0),
        })
    return result


def managed_symbols() -> set[str]:
    """Symbols with a net open filled quantity or a live unfilled entry; closed ones are excluded.

    Net quantity includes Alpaca-reported exit fills the bot did not record. Fills that could not
    be attributed to a bot pool do not make a symbol managed.
    """
    net: dict[str, float] = {}
    for fill in managed_fills():
        if fill["pool"] == "unattributed":
            continue
        sign = 1 if fill["side"] == "buy" else -1
        net[fill["symbol"]] = net.get(fill["symbol"], 0.0) + sign * float(fill["filled_qty"])
    with connect() as db:
        pending = db.execute("""
          SELECT DISTINCT symbol FROM orders
          WHERE side='buy' AND COALESCE(filled_qty, 0) = 0
            AND status IN ('accepted','new','partially_filled','pending_new')
        """).fetchall()
    return {symbol for symbol, qty in net.items() if qty > 0.000001} | {
        row["symbol"] for row in pending}


def position_assignments() -> dict[str, str]:
    """Explicit operator pool assignments; they outrank order-history inference."""
    with connect() as db:
        rows = db.execute("""
          SELECT symbol, pool FROM position_assignments ORDER BY symbol
        """).fetchall()
    return {row["symbol"]: row["pool"] for row in rows}


def save_position_assignment(symbol: str, pool: str, note: str | None = None):
    with connect() as db:
        db.execute("""
          INSERT INTO position_assignments(symbol, pool, note) VALUES (%s, %s, %s)
          ON CONFLICT(symbol) DO UPDATE SET pool=excluded.pool, note=excluded.note,
            assigned_at=now()
        """, (symbol, pool, note))


def managed_pool_assignments() -> dict[str, str]:
    with connect() as db:
        rows = db.execute("""
          SELECT DISTINCT ON (symbol) symbol, pool FROM (
            SELECT symbol, pool, 1 AS priority, assigned_at AS decided_at
            FROM position_assignments
            UNION ALL
            SELECT symbol, pool, 0 AS priority, created_at AS decided_at
            FROM orders
            WHERE side='buy'
              AND status IN ('accepted','filled','new','partially_filled','pending_new')
          ) candidates
          ORDER BY symbol, priority DESC, decided_at DESC
        """).fetchall()
    return {row["symbol"]: row["pool"] for row in rows}


def bot_origin_symbols() -> set[str]:
    """Symbols the bot has recorded an order for, used to flag unmanaged bot positions."""
    with connect() as db:
        rows = db.execute("""
          SELECT DISTINCT symbol FROM orders
          WHERE client_order_id LIKE 'kt-%' AND symbol IS NOT NULL
          UNION
          SELECT DISTINCT symbol FROM broker_order_metadata
          WHERE client_order_id LIKE 'kt-%' AND symbol IS NOT NULL
        """).fetchall()
    return {row["symbol"] for row in rows}


def entry_count_since(seconds: int) -> int:
    """New buy reservations created within the window, used for burst-entry caps."""
    if seconds < 1:
        raise ValueError("seconds must be at least 1")
    with connect() as db:
        row = db.execute("""
          SELECT count(*) AS entries FROM orders
          WHERE side='buy' AND parent_broker_order_id IS NULL
            AND status IN ('pending','accepted','filled','new','partially_filled','pending_new')
            AND COALESCE(filled_at, submitted_at, created_at) >= now() - make_interval(secs => %s)
        """, (seconds,)).fetchone()
    return int(row["entries"]) if row else 0


def managed_order_id(symbol: str, pool: str):
    with connect() as db:
        row = db.execute("""
          SELECT broker_order_id FROM orders
          WHERE symbol=%s AND pool=%s AND side='buy' AND parent_broker_order_id IS NULL
            AND broker_order_id IS NOT NULL
            AND status IN ('accepted','filled','new','partially_filled','pending_new')
          ORDER BY created_at DESC LIMIT 1
        """, (symbol, pool)).fetchone()
    return row["broker_order_id"] if row else None


def managed_order_take_profit_price(symbol: str, pool: str):
    """Recorded take-profit price for the latest managed entry, if any."""
    with connect() as db:
        row = db.execute("""
          SELECT (strategy_config->>'submitted_take_profit_price')::double precision AS target
          FROM orders
          WHERE symbol=%s AND pool=%s AND side='buy'
            AND strategy_config ? 'submitted_take_profit_price'
            AND status IN ('accepted','filled','new','partially_filled','pending_new')
          ORDER BY created_at DESC LIMIT 1
        """, (symbol, pool)).fetchone()
    return float(row["target"]) if row and row["target"] is not None else None


def managed_order_stop_loss_pct(symbol: str, pool: str):
    with connect() as db:
        row = db.execute("""
          SELECT stop_loss_pct FROM orders
          WHERE symbol=%s AND pool=%s AND side='buy' AND stop_loss_pct IS NOT NULL
            AND status IN ('accepted','filled','new','partially_filled','pending_new')
          ORDER BY created_at DESC LIMIT 1
        """, (symbol, pool)).fetchone()
    return float(row["stop_loss_pct"]) if row else None


def latest_backtest(symbol: str):
    with connect() as db:
        return db.execute("SELECT * FROM backtest_metrics WHERE symbol=%s", (symbol,)).fetchone()


def save_strategy_validation(config_hash: str, strategy: str, config: dict,
                             out_of_sample_trades: int,
                             mean_net_return_pct: float | None,
                             ci_low: float | None, ci_high: float | None,
                             validated: bool, report: dict,
                             scheme_version: int = VALIDATION_SCHEME_VERSION):
    with connect() as db:
        db.execute("""
          INSERT INTO strategy_validation(
            config_hash, strategy, config, out_of_sample_trades, mean_net_return_pct,
            ci_low, ci_high, validated, report, scheme_version
          ) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s::jsonb, %s)
          ON CONFLICT(config_hash) DO UPDATE SET
            strategy=excluded.strategy, config=excluded.config, evaluated_at=now(),
            out_of_sample_trades=excluded.out_of_sample_trades,
            mean_net_return_pct=excluded.mean_net_return_pct,
            ci_low=excluded.ci_low, ci_high=excluded.ci_high,
            validated=excluded.validated, report=excluded.report,
            scheme_version=excluded.scheme_version
        """, (config_hash, strategy, json.dumps(config), out_of_sample_trades,
              mean_net_return_pct, ci_low, ci_high, validated, json.dumps(report),
              scheme_version))


def purge_strategy_validation_before_scheme(scheme_version: int) -> int:
    """Delete verdicts produced by older validation schemes; returns the count."""
    with connect() as db:
        result = db.execute(
            "DELETE FROM strategy_validation WHERE scheme_version < %s",
            (scheme_version,))
        return int(result.rowcount or 0)


def latest_strategy_validation(config_hash: str,
                               scheme_version: int = VALIDATION_SCHEME_VERSION):
    """Only a record from the current validation scheme can satisfy a gate."""
    with connect() as db:
        return db.execute("""
          SELECT * FROM strategy_validation
          WHERE config_hash=%s AND scheme_version=%s
        """, (config_hash, scheme_version)).fetchone()


def latest_account_snapshot():
    with connect() as db:
        return db.execute("SELECT * FROM account_snapshots ORDER BY captured_at DESC LIMIT 1").fetchone()


def stored_symbols() -> list[str]:
    """Symbols with stored minute bars; the database-backed research universe."""
    with connect() as db:
        rows = db.execute("SELECT DISTINCT symbol FROM bars ORDER BY symbol").fetchall()
    return [row["symbol"] for row in rows]


def newest_account_snapshot_at():
    """Timestamp of the newest snapshot; the watchdog's liveness signal."""
    with connect() as db:
        row = db.execute("SELECT MAX(captured_at) AS captured_at FROM account_snapshots").fetchone()
    return row["captured_at"] if row else None


def save_universe_snapshot(records: list[dict]):
    with connect() as db:
        db.execute("DELETE FROM universe_screen")
        db.cursor().executemany("""
          INSERT INTO universe_screen(symbol, price, avg_dollar_volume, selected, reason)
          VALUES (%(symbol)s, %(price)s, %(avg_dollar_volume)s, %(selected)s, %(reason)s)
        """, records)


def latest_universe_snapshot() -> list[dict]:
    with connect() as db:
        rows = db.execute("""
          SELECT symbol, checked_at, price, avg_dollar_volume, selected, reason
          FROM universe_screen ORDER BY selected DESC, avg_dollar_volume DESC NULLS LAST, symbol
        """).fetchall()
    return list(rows)


def save_extended_hours_samples(rows: list[dict], retention_days: int = 30):
    with connect() as db:
        db.cursor().executemany("""
          INSERT INTO extended_hours_samples(sampled_at, session, symbol, feed, overnight_tradable,
            overnight_halted, bid, ask, bid_size, ask_size, spread_bps, quote_ts)
          VALUES (%(sampled_at)s, %(session)s, %(symbol)s, %(feed)s, %(overnight_tradable)s,
            %(overnight_halted)s, %(bid)s, %(ask)s, %(bid_size)s, %(ask_size)s,
            %(spread_bps)s, %(quote_ts)s)
          ON CONFLICT DO NOTHING
        """, rows)
        db.execute("DELETE FROM extended_hours_samples WHERE sampled_at < now() - make_interval(days => %s)",
                   (retention_days,))


def extended_hours_report(days: int = 7) -> dict:
    """Spreads count only quotes at most 10 minutes old; stale quotes show as lower coverage."""
    params = {"days": days}
    with connect() as db:
        sessions = db.execute("""
          SELECT session, count(*) AS samples, count(DISTINCT symbol) AS symbols,
                 min(sampled_at) AS first_sample, max(sampled_at) AS last_sample,
                 round((100.0 * count(*) FILTER (WHERE spread_bps IS NOT NULL AND quote_ts >= sampled_at - interval '10 minutes')
                        / count(*))::numeric, 1) AS fresh_quote_pct,
                 round((percentile_cont(0.5) WITHIN GROUP (ORDER BY spread_bps)
                        FILTER (WHERE quote_ts >= sampled_at - interval '10 minutes'))::numeric, 2) AS median_spread_bps,
                 round((percentile_cont(0.9) WITHIN GROUP (ORDER BY spread_bps)
                        FILTER (WHERE quote_ts >= sampled_at - interval '10 minutes'))::numeric, 2) AS p90_spread_bps
          FROM extended_hours_samples
          WHERE sampled_at >= now() - make_interval(days => %(days)s)
          GROUP BY session ORDER BY session
        """, params).fetchall()
        symbols = db.execute("""
          SELECT session, symbol, count(*) AS samples,
                 bool_or(overnight_tradable) AS overnight_tradable,
                 bool_or(overnight_halted) AS overnight_halted,
                 round((100.0 * count(*) FILTER (WHERE spread_bps IS NOT NULL AND quote_ts >= sampled_at - interval '10 minutes')
                        / count(*))::numeric, 1) AS fresh_quote_pct,
                 round((percentile_cont(0.5) WITHIN GROUP (ORDER BY spread_bps)
                        FILTER (WHERE quote_ts >= sampled_at - interval '10 minutes'))::numeric, 2) AS median_spread_bps,
                 round((percentile_cont(0.9) WITHIN GROUP (ORDER BY spread_bps)
                        FILTER (WHERE quote_ts >= sampled_at - interval '10 minutes'))::numeric, 2) AS p90_spread_bps,
                 round((avg(bid_size + ask_size) FILTER (WHERE quote_ts >= sampled_at - interval '10 minutes'))::numeric, 0)
                   AS avg_quoted_size
          FROM extended_hours_samples
          WHERE sampled_at >= now() - make_interval(days => %(days)s)
          GROUP BY session, symbol ORDER BY session, median_spread_bps NULLS LAST, symbol
        """, params).fetchall()
    return {"days": days, "by_session": list(sessions), "by_symbol": list(symbols)}
