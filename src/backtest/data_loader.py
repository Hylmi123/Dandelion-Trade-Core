import csv
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from src.backtest.models import BacktestBar, WFOResult
from src.models.schemas import Candle

_REQUIRED_FIELDS = ("timestamp", "open", "high", "low", "close", "volume")
_TRUE_FLAGS = frozenset({"1", "true", "yes", "y"})


def _parse_timestamp_utc(raw: object) -> datetime:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"Invalid timestamp value: {raw!r}.")
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw) / 1000.0, tz=UTC)
    text = str(raw).strip()
    if not text:
        raise ValueError("Empty timestamp value.")
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1000.0, tz=UTC)
    normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_decimal(raw: object, field_name: str) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"Missing or invalid decimal field '{field_name}': {raw!r}.")
    text = str(raw).strip()
    if not text:
        raise ValueError(f"Empty decimal field '{field_name}'.")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal value for '{field_name}': {raw!r}.") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal value for '{field_name}': {raw!r}.")
    return dec


def _parse_optional_decimal(raw: object, field_name: str) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return _parse_decimal(raw, field_name)


def _parse_bool(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in _TRUE_FLAGS


def _row_to_backtest_bar(
    row: Mapping[str, object],
    *,
    symbol: str,
    timeframe: str,
) -> BacktestBar:
    for req in _REQUIRED_FIELDS:
        if req not in row or row[req] is None or str(row[req]).strip() == "":
            raise ValueError(f"Missing required historical bar field '{req}'.")

    ts = _parse_timestamp_utc(row["timestamp"])
    open_d = _parse_decimal(row["open"], "open")
    high_d = _parse_decimal(row["high"], "high")
    low_d = _parse_decimal(row["low"], "low")
    close_d = _parse_decimal(row["close"], "close")
    vol_d = _parse_decimal(row["volume"], "volume")

    mark_d = _parse_optional_decimal(row.get("mark_price"), "mark_price") or close_d
    index_d = _parse_optional_decimal(row.get("index_price"), "index_price")
    funding_d = _parse_optional_decimal(row.get("funding_rate"), "funding_rate") or Decimal(0)
    oi_d = _parse_optional_decimal(row.get("open_interest_usdt"), "open_interest_usdt")
    interval_raw = row.get("funding_interval_hours")
    interval_h = (
        8
        if interval_raw is None or str(interval_raw).strip() == ""
        else int(str(interval_raw).strip())
    )

    candle = Candle(
        symbol=symbol,
        timeframe=timeframe,
        timestamp=ts,
        open=float(open_d),
        high=float(high_d),
        low=float(low_d),
        close=float(close_d),
        volume=float(vol_d),
    )
    return BacktestBar(
        candle=candle,
        mark_price=mark_d,
        index_price=index_d,
        funding_rate=funding_d,
        funding_interval_hours=interval_h,
        open_interest_usdt=oi_d,
        macro_event_active=_parse_bool(row.get("macro_event_active")),
    )


def load_backtest_bars_from_csv_text(
    csv_text: str,
    *,
    symbol: str,
    timeframe: str = "1h",
) -> tuple[BacktestBar, ...]:
    """Parse, deduplicate, and chronologically sort BacktestBars from CSV text."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        raise ValueError("CSV input is empty or missing a header row.")

    by_ts: dict[datetime, BacktestBar] = {}
    for row in reader:
        bar = _row_to_backtest_bar(row, symbol=symbol, timeframe=timeframe)
        by_ts[bar.timestamp] = bar

    if not by_ts:
        raise ValueError("CSV input contains header only and zero data rows.")
    return tuple(by_ts[ts] for ts in sorted(by_ts))


def load_backtest_bars_from_csv(
    path: Path | str,
    *,
    symbol: str,
    timeframe: str = "1h",
) -> tuple[BacktestBar, ...]:
    """Load BacktestBars from a local CSV file path."""
    content = Path(path).read_text(encoding="utf-8")
    return load_backtest_bars_from_csv_text(content, symbol=symbol, timeframe=timeframe)


def load_backtest_bars_from_json_text(
    json_text: str,
    *,
    symbol: str,
    timeframe: str = "1h",
) -> tuple[BacktestBar, ...]:
    """Parse, deduplicate, and chronologically sort BacktestBars from a JSON array string."""
    parsed = json.loads(json_text)
    if not isinstance(parsed, list):
        raise TypeError("JSON historical bar input must be a list of objects.")

    by_ts: dict[datetime, BacktestBar] = {}
    for item in parsed:
        if not isinstance(item, dict):
            raise TypeError("Each historical bar JSON entry must be an object.")
        bar = _row_to_backtest_bar(item, symbol=symbol, timeframe=timeframe)
        by_ts[bar.timestamp] = bar

    if not by_ts:
        raise ValueError("JSON historical bar array is empty.")
    return tuple(by_ts[ts] for ts in sorted(by_ts))


def load_backtest_bars_from_json(
    path: Path | str,
    *,
    symbol: str,
    timeframe: str = "1h",
) -> tuple[BacktestBar, ...]:
    """Load BacktestBars from a local JSON file path."""
    content = Path(path).read_text(encoding="utf-8")
    return load_backtest_bars_from_json_text(content, symbol=symbol, timeframe=timeframe)


def save_wfo_report_json(result: WFOResult, output_path: Path | str) -> Path:
    """Persist a WFOResult report cleanly as formatted JSON."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return dest