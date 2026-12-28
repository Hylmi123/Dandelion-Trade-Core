import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from src.backtest.models import BacktestBar
from src.models.schemas import Candle
from src.storage.sqlite_store import SQLiteAuditStorage

_V2_DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS historical_bars (
    symbol                 TEXT    NOT NULL,
    timeframe              TEXT    NOT NULL,
    timestamp              TEXT    NOT NULL,
    open                   TEXT    NOT NULL,
    high                   TEXT    NOT NULL,
    low                    TEXT    NOT NULL,
    close                  TEXT    NOT NULL,
    volume                 TEXT    NOT NULL,
    mark_price             TEXT    NOT NULL,
    index_price            TEXT    NULL,
    funding_rate           TEXT    NOT NULL,
    funding_interval_hours INTEGER NOT NULL DEFAULT 8,
    open_interest_usdt     TEXT    NULL,
    macro_event_active     INTEGER NOT NULL DEFAULT 0 CHECK (macro_event_active IN (0, 1)),
    PRIMARY KEY (symbol, timeframe, timestamp)
);

CREATE TABLE IF NOT EXISTS order_flow_snapshots (
    symbol                 TEXT    NOT NULL,
    as_of_utc              TEXT    NOT NULL,
    active_venues_json     TEXT    NOT NULL,
    world_delta_usdt       TEXT    NOT NULL,
    world_delta_norm       TEXT    NOT NULL,
    quarter_hour_imb_norm  TEXT    NULL,
    vpin                   TEXT    NULL,
    liq_burst_alert        INTEGER NOT NULL DEFAULT 0 CHECK (liq_burst_alert IN (0, 1)),
    PRIMARY KEY (symbol, as_of_utc)
);
"""


class MigrationResult(BaseModel):
    """Audit summary returned by migrate_sqlite_v1_to_v2."""

    model_config = ConfigDict(frozen=True)

    from_version: int
    to_version: int
    already_current: bool
    backup_path: Path | None = None


def _parse_utc(raw: object) -> datetime:
    dt = datetime.fromisoformat(str(raw))
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def migrate_sqlite_v1_to_v2(
    db_path: Path | str,
    *,
    backup_dir: Path | str | None = None,
) -> MigrationResult:
    """Safely upgrade a local WAL SQLite database from v1 to v2 with backup-first guarantee."""
    target = Path(db_path)
    if not target.exists():
        # Initialize fresh v1 schema first so triggers and base tables always exist
        with SQLiteAuditStorage(target):
            pass

    conn = sqlite3.connect(str(target))
    try:
        row = conn.execute("PRAGMA user_version;").fetchone()
        current_version = int(row[0]) if row is not None else 0
    finally:
        conn.close()

    if current_version >= 2:
        return MigrationResult(
            from_version=current_version,
            to_version=current_version,
            already_current=True,
            backup_path=None,
        )

    ts_label = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    bak_root = Path(backup_dir) if backup_dir is not None else target.parent / "backups"
    backup_path = bak_root / f"{target.stem}_pre_v2_{ts_label}.db"
    with SQLiteAuditStorage(target) as store:
        store.backup_to(backup_path)

    mig_conn = sqlite3.connect(str(target))
    try:
        with mig_conn:
            mig_conn.executescript(_V2_DDL_SCRIPT)
            mig_conn.execute("PRAGMA user_version=2;")
    finally:
        mig_conn.close()

    return MigrationResult(
        from_version=current_version,
        to_version=2,
        already_current=False,
        backup_path=backup_path,
    )


def save_historical_bars_v2(db_path: Path | str, bars: Sequence[BacktestBar]) -> int:
    """Persist BacktestBars into SQLite v2 historical_bars table losslessly as TEXT decimals."""
    if not bars:
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            for bar in bars:
                c = bar.candle
                conn.execute(
                    """
                    INSERT INTO historical_bars (
                        symbol, timeframe, timestamp, open, high, low, close, volume,
                        mark_price, index_price, funding_rate, funding_interval_hours,
                        open_interest_usdt, macro_event_active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, timeframe, timestamp) DO UPDATE SET
                        open = excluded.open,
                        high = excluded.high,
                        low = excluded.low,
                        close = excluded.close,
                        volume = excluded.volume,
                        mark_price = excluded.mark_price,
                        index_price = excluded.index_price,
                        funding_rate = excluded.funding_rate,
                        funding_interval_hours = excluded.funding_interval_hours,
                        open_interest_usdt = excluded.open_interest_usdt,
                        macro_event_active = excluded.macro_event_active
                    """,
                    (
                        c.symbol,
                        c.timeframe,
                        c.timestamp.isoformat(),
                        str(c.open),
                        str(c.high),
                        str(c.low),
                        str(c.close),
                        str(c.volume),
                        str(bar.mark_price),
                        None if bar.index_price is None else str(bar.index_price),
                        str(bar.funding_rate),
                        bar.funding_interval_hours,
                        None if bar.open_interest_usdt is None else str(bar.open_interest_usdt),
                        int(bar.macro_event_active),
                    ),
                )
    finally:
        conn.close()
    return len(bars)


def load_historical_bars_v2(
    db_path: Path | str,
    *,
    symbol: str,
    timeframe: str,
) -> tuple[BacktestBar, ...]:
    """Load chronologically sorted BacktestBars from SQLite v2 historical_bars table."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            """
            SELECT
                symbol, timeframe, timestamp, open, high, low, close, volume,
                mark_price, index_price, funding_rate, funding_interval_hours,
                open_interest_usdt, macro_event_active
            FROM historical_bars
            WHERE symbol = ? AND timeframe = ?
            ORDER BY timestamp ASC
            """,
            (symbol, timeframe),
        ).fetchall()
    finally:
        conn.close()

    return tuple(
        BacktestBar(
            candle=Candle(
                symbol=str(r[0]),
                timeframe=str(r[1]),
                timestamp=_parse_utc(r[2]),
                open=float(str(r[3])),
                high=float(str(r[4])),
                low=float(str(r[5])),
                close=float(str(r[6])),
                volume=float(str(r[7])),
            ),
            mark_price=Decimal(str(r[8])),
            index_price=None if r[9] is None else Decimal(str(r[9])),
            funding_rate=Decimal(str(r[10])),
            funding_interval_hours=int(r[11]),
            open_interest_usdt=None if r[12] is None else Decimal(str(r[12])),
            macro_event_active=bool(r[13]),
        )
        for r in rows
    )