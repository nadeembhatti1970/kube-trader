"""Historical ETF constituent snapshots for point-in-time research universes.

Live research screens today's holdings, which cannot tell us what the index held
last year. Dropping dated snapshots into a directory fixes that: each file is named
with its as-of date and lists the constituents, and the file applies from its date
until the next snapshot.

Expected layout — one file per snapshot, CSV or XLSX, with a header row containing a
``ticker`` or ``symbol`` column:

    data/constituents/2025-06-30-spy.csv
    data/constituents/2025-09-30-spy.csv
    data/constituents/2025-12-31-spy.xlsx

Sessions on or before the earliest snapshot inherit it; sessions *before* the first
snapshot have no membership and are excluded, so the result fails closed rather than
assuming today's list held then.
"""
import csv
import re
from datetime import date
from pathlib import Path

SNAPSHOT_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")
TICKER_HEADERS = {"ticker", "symbol", "ticker symbol"}
# Rows in issuer workbooks that are cash, futures, or totals rather than equities.
NON_TICKERS = {"", "-", "cash", "usd", "total", "totals", "net assets"}


def parse_snapshot(path: Path) -> set[str]:
    """Constituent symbols from one snapshot file."""
    if path.suffix.lower() in {".xlsx", ".xls"}:
        import pandas as pd

        frame = pd.read_excel(path, header=None, engine="openpyxl")
        rows = frame.itertuples(index=False, name=None)
        names, symbols = [], []
        for row in rows:
            if not names:
                names = [str(value).strip().lower() for value in row]
                continue
            symbols.append(row)
        if not any(header in TICKER_HEADERS for header in names):
            raise ValueError(f"No ticker column in {path.name}")
        column = next(index for index, header in enumerate(names)
                      if header in TICKER_HEADERS)
        values = [row[column] for row in symbols if column < len(row)]
    else:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            header = None
            column = None
            values = []
            for row in reader:
                if header is None:
                    header = [cell.strip().lower() for cell in row]
                    if any(name in TICKER_HEADERS for name in header):
                        column = next(index for index, name in enumerate(header)
                                      if name in TICKER_HEADERS)
                        continue
                    header = []
                    continue
                if column is not None and column < len(row):
                    values.append(row[column])
        if column is None:
            raise ValueError(f"No ticker column in {path.name}")
    symbols = {
        str(value).strip().upper() for value in values
        if str(value).strip().lower() not in NON_TICKERS
    }
    return {symbol for symbol in symbols if symbol and symbol.isascii()}


def load_snapshots(directory: str | Path) -> list[tuple[date, set[str]]]:
    """Snapshot date and membership, oldest first."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    snapshots = []
    for path in sorted(root.iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".csv", ".xlsx", ".xls"}:
            continue
        match = SNAPSHOT_DATE.search(path.name)
        if not match:
            continue
        symbols = parse_snapshot(path)
        if symbols:
            snapshots.append((date.fromisoformat(match.group(1)), symbols))
    snapshots.sort(key=lambda item: item[0])
    return snapshots


def membership_by_session(snapshots: list[tuple[date, set[str]]],
                          sessions: list[date]) -> dict[date, set[str]]:
    """Apply each snapshot from its date until the next one; fail closed before the first."""
    if not snapshots:
        return {}
    allowed: dict[date, set[str]] = {}
    for session in sorted(set(sessions)):
        current = None
        for snapshot_date, symbols in snapshots:
            if snapshot_date <= session:
                current = symbols
            else:
                break
        if current is not None:
            allowed[session] = set(current)
    return allowed
