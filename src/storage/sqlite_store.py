import json
import sqlite3
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Self
from uuid import UUID

from src.execution.allocation_models import StrategySleeve
from src.execution.live_models import ExecutionOutcome, ExecutionTelemetry
from src.fees.fee_registry import ExecutionRole
from src.models.schemas import OrderSide
from src.security.vault import AuditAction, EncryptedCredentialRecord, VaultAuditEvent
from src.storage.repositories import (
    AppendOnlyViolationError,
    DecisionLogRecord,
    WaveAllocationLogRecord,
)

_SCHEMA_VERSION = 1

_DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS encrypted_credentials (
    account_id              TEXT    NOT NULL,
    exchange_id             TEXT    NOT NULL,
    schema_version          INTEGER NOT NULL CHECK (schema_version >= 1),
    key_version             TEXT    NOT NULL,
    wrapped_dek_b64         TEXT    NOT NULL,
    payload_nonce_b64       TEXT    NOT NULL,
    ciphertext_b64          TEXT    NOT NULL,
    api_key_fingerprint     TEXT    NOT NULL CHECK (length(api_key_fingerprint) = 12),
    whitelisted_ips_json    TEXT    NOT NULL,
    permissions_verified_at TEXT    NOT NULL,
    created_at              TEXT    NOT NULL,
    rotated_at              TEXT    NULL,
    revoked                 INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    PRIMARY KEY (account_id, exchange_id)
);

CREATE TABLE IF NOT EXISTS seen_client_order_ids (
    client_order_id TEXT PRIMARY KEY,
    recorded_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_kv_state (
    state_key  TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_log (
    decision_id          TEXT PRIMARY KEY,
    timestamp            TEXT NOT NULL,
    market_type          TEXT NOT NULL,
    symbol               TEXT NOT NULL,
    regime               TEXT NOT NULL,
    action               TEXT NOT NULL,
    total_score          TEXT NOT NULL,
    activation_threshold TEXT NOT NULL,
    breakdown_json       TEXT NOT NULL,
    rejection_reason     TEXT NULL
);

CREATE TABLE IF NOT EXISTS wave_allocation_log (
    wave_id                      TEXT    PRIMARY KEY,
    created_at                   TEXT    NOT NULL,
    symbol                       TEXT    NOT NULL,
    side                         TEXT    NULL,
    approved                     INTEGER NOT NULL CHECK (approved IN (0, 1)),
    reference_price              TEXT    NOT NULL,
    entry_side_liquidity_usdt    TEXT    NOT NULL,
    exit_side_liquidity_usdt     TEXT    NOT NULL,
    aggregate_liquidity_cap_usdt TEXT    NOT NULL,
    total_desired_notional_usdt  TEXT    NOT NULL,
    total_approved_notional_usdt TEXT    NOT NULL,
    total_approved_quantity      TEXT    NOT NULL,
    regime_label                 TEXT    NOT NULL,
    risk_multiplier              TEXT    NOT NULL,
    rejection_reason             TEXT    NULL
);

CREATE TABLE IF NOT EXISTS execution_telemetry_log (
    client_order_id          TEXT    PRIMARY KEY,
    recorded_at              TEXT    NOT NULL,
    wave_id                  TEXT    NOT NULL,
    account_id               TEXT    NOT NULL,
    sleeve                   TEXT    NOT NULL,
    symbol                   TEXT    NOT NULL,
    side                     TEXT    NOT NULL,
    outcome                  TEXT    NOT NULL,
    exchange_order_id        TEXT    NULL,
    requested_quantity       TEXT    NOT NULL,
    filled_quantity          TEXT    NOT NULL,
    fill_ratio               TEXT    NOT NULL,
    intended_price           TEXT    NOT NULL,
    avg_fill_price           TEXT    NULL,
    mark_price_at_entry      TEXT    NULL,
    funding_rate_at_entry    TEXT    NULL,
    spread_pct_at_submit     TEXT    NOT NULL,
    realized_slippage_bps    TEXT    NULL,
    entry_role               TEXT    NOT NULL,
    maker_assumed            INTEGER NOT NULL CHECK (maker_assumed IN (0, 1)),
    estimated_fee_usdt       TEXT    NOT NULL,
    submit_to_terminal_ms    INTEGER NOT NULL CHECK (submit_to_terminal_ms >= 0),
    sl_order_id              TEXT    NULL,
    tp_order_id              TEXT    NULL,
    sl_protected             INTEGER NOT NULL CHECK (sl_protected IN (0, 1)),
    emergency_close_order_id TEXT    NULL,
    note                     TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sqlite_exec_tel_account_time
ON execution_telemetry_log (account_id, recorded_at DESC);

CREATE TABLE IF NOT EXISTS security_audit_log (
    event_id            TEXT    PRIMARY KEY,
    timestamp           TEXT    NOT NULL,
    action              TEXT    NOT NULL,
    account_id          TEXT    NOT NULL,
    exchange_id         TEXT    NOT NULL,
    actor               TEXT    NOT NULL,
    key_version         TEXT    NULL,
    api_key_fingerprint TEXT    NULL,
    success             INTEGER NOT NULL CHECK (success IN (0, 1)),
    detail              TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sqlite_sec_audit_account_time
ON security_audit_log (account_id, timestamp DESC);
"""

_IMMUTABLE_TABLES = (
    "decision_log",
    "wave_allocation_log",
    "execution_telemetry_log",
    "security_audit_log",
)


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _opt_decimal(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _parse_utc(raw: object) -> datetime:
    dt = datetime.fromisoformat(str(raw))
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _opt_utc(raw: object) -> datetime | None:
    return None if raw is None else _parse_utc(raw)


class SQLiteAuditStorage:
    """Zero-Docker local WAL SQLite store implementing AuditStorageProtocol + state recovery."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(_DDL_SCRIPT)
            for table in _IMMUTABLE_TABLES:
                self._conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS trg_{table}_no_update
                    BEFORE UPDATE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, 'Table {table} is append-only; UPDATE prohibited.');
                    END;
                    """
                )
                self._conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS trg_{table}_no_delete
                    BEFORE DELETE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, 'Table {table} is append-only; DELETE prohibited.');
                    END;
                    """
                )
            self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION};")

    @property
    def db_path(self) -> Path:
        return self._db_path

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def backup_to(self, destination_path: Path | str) -> Path:
        """Perform a WAL-safe online backup copy of the SQLite database."""
        dest = Path(destination_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return dest

    def append_decision(self, record: DecisionLogRecord) -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO decision_log (
                        decision_id, timestamp, market_type, symbol, regime, action,
                        total_score, activation_threshold, breakdown_json, rejection_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(record.decision_id),
                        record.timestamp.isoformat(),
                        record.market_type,
                        record.symbol,
                        record.regime,
                        record.action,
                        str(record.total_score),
                        str(record.activation_threshold),
                        record.breakdown_json,
                        record.rejection_reason,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AppendOnlyViolationError(
                f"Duplicate immutable decision_id '{record.decision_id}'."
            ) from exc

    def append_wave_allocation(self, record: WaveAllocationLogRecord) -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO wave_allocation_log (
                        wave_id, created_at, symbol, side, approved, reference_price,
                        entry_side_liquidity_usdt, exit_side_liquidity_usdt,
                        aggregate_liquidity_cap_usdt, total_desired_notional_usdt,
                        total_approved_notional_usdt, total_approved_quantity,
                        regime_label, risk_multiplier, rejection_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.wave_id,
                        record.created_at.isoformat(),
                        record.symbol,
                        record.side,
                        int(record.approved),
                        str(record.reference_price),
                        str(record.entry_side_liquidity_usdt),
                        str(record.exit_side_liquidity_usdt),
                        str(record.aggregate_liquidity_cap_usdt),
                        str(record.total_desired_notional_usdt),
                        str(record.total_approved_notional_usdt),
                        str(record.total_approved_quantity),
                        record.regime_label,
                        str(record.risk_multiplier),
                        record.rejection_reason,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AppendOnlyViolationError(
                f"Duplicate immutable wave_id '{record.wave_id}'."
            ) from exc

    def append_execution_telemetry(self, record: ExecutionTelemetry) -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO execution_telemetry_log (
                        client_order_id, recorded_at, wave_id, account_id, sleeve, symbol,
                        side, outcome, exchange_order_id, requested_quantity, filled_quantity,
                        fill_ratio, intended_price, avg_fill_price, mark_price_at_entry,
                        funding_rate_at_entry, spread_pct_at_submit, realized_slippage_bps,
                        entry_role, maker_assumed, estimated_fee_usdt, submit_to_terminal_ms,
                        sl_order_id, tp_order_id, sl_protected, emergency_close_order_id, note
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        record.client_order_id,
                        record.recorded_at.isoformat(),
                        record.wave_id,
                        record.account_id,
                        record.sleeve.value,
                        record.symbol,
                        record.side.value,
                        record.outcome.value,
                        record.exchange_order_id,
                        str(record.requested_quantity),
                        str(record.filled_quantity),
                        str(record.fill_ratio),
                        str(record.intended_price),
                        None if record.avg_fill_price is None else str(record.avg_fill_price),
                        (
                            None
                            if record.mark_price_at_entry is None
                            else str(record.mark_price_at_entry)
                        ),
                        (
                            None
                            if record.funding_rate_at_entry is None
                            else str(record.funding_rate_at_entry)
                        ),
                        str(record.spread_pct_at_submit),
                        (
                            None
                            if record.realized_slippage_bps is None
                            else str(record.realized_slippage_bps)
                        ),
                        record.entry_role.value,
                        int(record.maker_assumed),
                        str(record.estimated_fee_usdt),
                        record.submit_to_terminal_ms,
                        record.sl_order_id,
                        record.tp_order_id,
                        int(record.sl_protected),
                        record.emergency_close_order_id,
                        record.note,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AppendOnlyViolationError(
                f"Duplicate immutable client_order_id '{record.client_order_id}'."
            ) from exc

    def append_security_event(self, event: VaultAuditEvent) -> None:
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    """
                    INSERT INTO security_audit_log (
                        event_id, timestamp, action, account_id, exchange_id, actor,
                        key_version, api_key_fingerprint, success, detail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(event.event_id),
                        event.timestamp.isoformat(),
                        event.action.value,
                        event.account_id,
                        event.exchange_id,
                        event.actor,
                        event.key_version,
                        event.api_key_fingerprint,
                        int(event.success),
                        event.detail,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise AppendOnlyViolationError(
                f"Duplicate immutable event_id '{event.event_id}'."
            ) from exc

    def list_execution_telemetry(self, *, limit: int = 100) -> tuple[ExecutionTelemetry, ...]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    client_order_id, recorded_at, wave_id, account_id, sleeve, symbol,
                    side, outcome, exchange_order_id, requested_quantity, filled_quantity,
                    fill_ratio, intended_price, avg_fill_price, mark_price_at_entry,
                    funding_rate_at_entry, spread_pct_at_submit, realized_slippage_bps,
                    entry_role, maker_assumed, estimated_fee_usdt, submit_to_terminal_ms,
                    sl_order_id, tp_order_id, sl_protected, emergency_close_order_id, note
                FROM execution_telemetry_log
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()

        return tuple(
            ExecutionTelemetry(
                client_order_id=str(r[0]),
                recorded_at=_parse_utc(r[1]),
                wave_id=str(r[2]),
                account_id=str(r[3]),
                sleeve=StrategySleeve(str(r[4])),
                symbol=str(r[5]),
                side=OrderSide(str(r[6])),
                outcome=ExecutionOutcome(str(r[7])),
                exchange_order_id=_opt_str(r[8]),
                requested_quantity=Decimal(str(r[9])),
                filled_quantity=Decimal(str(r[10])),
                fill_ratio=Decimal(str(r[11])),
                intended_price=Decimal(str(r[12])),
                avg_fill_price=_opt_decimal(r[13]),
                mark_price_at_entry=_opt_decimal(r[14]),
                funding_rate_at_entry=_opt_decimal(r[15]),
                spread_pct_at_submit=Decimal(str(r[16])),
                realized_slippage_bps=_opt_decimal(r[17]),
                entry_role=ExecutionRole(str(r[18])),
                maker_assumed=bool(r[19]),
                estimated_fee_usdt=Decimal(str(r[20])),
                submit_to_terminal_ms=int(r[21]),
                sl_order_id=_opt_str(r[22]),
                tp_order_id=_opt_str(r[23]),
                sl_protected=bool(r[24]),
                emergency_close_order_id=_opt_str(r[25]),
                note=str(r[26]),
            )
            for r in rows
        )

    def list_security_events(self, *, limit: int = 100) -> tuple[VaultAuditEvent, ...]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    event_id, timestamp, action, account_id, exchange_id, actor,
                    key_version, api_key_fingerprint, success, detail
                FROM security_audit_log
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()

        return tuple(
            VaultAuditEvent(
                event_id=UUID(str(r[0])),
                timestamp=_parse_utc(r[1]),
                action=AuditAction(str(r[2])),
                account_id=str(r[3]),
                exchange_id=str(r[4]),
                actor=str(r[5]),
                key_version=_opt_str(r[6]),
                api_key_fingerprint=_opt_str(r[7]),
                success=bool(r[8]),
                detail=str(r[9]),
            )
            for r in rows
        )

    def count_summary(self) -> dict[str, int]:
        queries = {
            "decisions": "SELECT COUNT(*) FROM decision_log",
            "wave_allocations": "SELECT COUNT(*) FROM wave_allocation_log",
            "execution_telemetry": "SELECT COUNT(*) FROM execution_telemetry_log",
            "security_events": "SELECT COUNT(*) FROM security_audit_log",
        }
        result: dict[str, int] = {}
        with self._lock:
            for name, sql in queries.items():
                row = self._conn.execute(sql).fetchone()
                result[name] = int(row[0]) if row is not None else 0
        return result

    # --- Crash-restart recovery helpers ---

    def mark_client_order_id_seen(
        self,
        client_order_id: str,
        *,
        recorded_at: datetime | None = None,
    ) -> None:
        ts = (recorded_at or datetime.now(tz=UTC)).astimezone(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_client_order_ids (client_order_id, recorded_at) "
                "VALUES (?, ?)",
                (client_order_id, ts),
            )

    def load_seen_client_order_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_order_id FROM seen_client_order_ids"
            ).fetchall()
        return {str(r[0]) for r in rows}

    def save_state_json(
        self,
        state_key: str,
        payload: dict[str, object],
        *,
        updated_at: datetime | None = None,
    ) -> None:
        ts = (updated_at or datetime.now(tz=UTC)).astimezone(UTC).isoformat()
        encoded = json.dumps(payload, separators=(",", ":"), default=str)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO runtime_kv_state (state_key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (state_key, encoded, ts),
            )

    def load_state_json(self, state_key: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM runtime_kv_state WHERE state_key = ?",
                (state_key,),
            ).fetchone()
        if row is None:
            return None
        parsed = json.loads(str(row[0]))
        if not isinstance(parsed, dict):
            return None
        return {str(k): v for k, v in parsed.items()}

    def save_encrypted_credential(self, record: EncryptedCredentialRecord) -> None:
        ips_json = json.dumps(list(record.whitelisted_ips), separators=(",", ":"))
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO encrypted_credentials (
                    account_id, exchange_id, schema_version, key_version,
                    wrapped_dek_b64, payload_nonce_b64, ciphertext_b64,
                    api_key_fingerprint, whitelisted_ips_json,
                    permissions_verified_at, created_at, rotated_at, revoked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, exchange_id) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    key_version = excluded.key_version,
                    wrapped_dek_b64 = excluded.wrapped_dek_b64,
                    payload_nonce_b64 = excluded.payload_nonce_b64,
                    ciphertext_b64 = excluded.ciphertext_b64,
                    api_key_fingerprint = excluded.api_key_fingerprint,
                    whitelisted_ips_json = excluded.whitelisted_ips_json,
                    permissions_verified_at = excluded.permissions_verified_at,
                    rotated_at = excluded.rotated_at,
                    revoked = excluded.revoked
                """,
                (
                    record.account_id,
                    record.exchange_id,
                    record.schema_version,
                    record.key_version,
                    record.wrapped_dek_b64,
                    record.payload_nonce_b64,
                    record.ciphertext_b64,
                    record.api_key_fingerprint,
                    ips_json,
                    record.permissions_verified_at.isoformat(),
                    record.created_at.isoformat(),
                    None if record.rotated_at is None else record.rotated_at.isoformat(),
                    int(record.revoked),
                ),
            )

    def load_encrypted_credentials(self) -> tuple[EncryptedCredentialRecord, ...]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    account_id, exchange_id, schema_version, key_version,
                    wrapped_dek_b64, payload_nonce_b64, ciphertext_b64,
                    api_key_fingerprint, whitelisted_ips_json,
                    permissions_verified_at, created_at, rotated_at, revoked
                FROM encrypted_credentials
                ORDER BY account_id, exchange_id
                """
            ).fetchall()

        results: list[EncryptedCredentialRecord] = []
        for r in rows:
            ips_raw = json.loads(str(r[8]))
            ips = tuple(str(ip) for ip in ips_raw) if isinstance(ips_raw, list) else ()
            results.append(
                EncryptedCredentialRecord(
                    account_id=str(r[0]),
                    exchange_id=str(r[1]),
                    schema_version=int(r[2]),
                    key_version=str(r[3]),
                    wrapped_dek_b64=str(r[4]),
                    payload_nonce_b64=str(r[5]),
                    ciphertext_b64=str(r[6]),
                    api_key_fingerprint=str(r[7]),
                    whitelisted_ips=ips,
                    permissions_verified_at=_parse_utc(r[9]),
                    created_at=_parse_utc(r[10]),
                    rotated_at=_opt_utc(r[11]),
                    revoked=bool(r[12]),
                )
            )
        return tuple(results)