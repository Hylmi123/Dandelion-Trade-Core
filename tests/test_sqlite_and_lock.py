import secrets
import socket
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from src.execution.allocation_models import StrategySleeve
from src.execution.live_models import ExecutionOutcome, ExecutionTelemetry
from src.fees import ExecutionRole
from src.models.schemas import OrderSide
from src.runtime.single_instance import (
    InstanceAlreadyRunningError,
    SingleInstanceLock,
    is_localhost_port_free,
)
from src.security import (
    CredentialVault,
    ExchangeApiPermissionSnapshot,
    LocalEnvKeyProvider,
)
from src.storage import (
    AppendOnlyViolationError,
    DecisionLogRecord,
    SQLiteAuditStorage,
    StorageAuditSinkAdapter,
    WaveAllocationLogRecord,
)

_NOW = datetime(2026, 12, 24, 9, 45, 0, tzinfo=UTC)


def test_sqlite_store_wal_exact_decimals_immutability_and_recovery(tmp_path: Path) -> None:
    db_file = tmp_path / "dandelion.db"
    backup_file = tmp_path / "backups" / "dandelion_bak.db"

    with SQLiteAuditStorage(db_file) as store:
        sink = StorageAuditSinkAdapter(store)
        kms = LocalEnvKeyProvider({"kek-v1": secrets.token_bytes(32)}, active_key_version="kek-v1")
        vault = CredentialVault(kms, audit_sink=sink, clock=lambda: _NOW)

        dec = DecisionLogRecord(
            decision_id=uuid4(),
            timestamp=_NOW,
            market_type="cex_perpetual_futures",
            symbol="BTC/USDT:USDT",
            regime="trend_pullback",
            action="BUY",
            total_score=Decimal("87.5000"),
            activation_threshold=Decimal("75.0000"),
            breakdown_json="[]",
        )
        store.append_decision(dec)
        with pytest.raises(AppendOnlyViolationError):
            store.append_decision(dec)

        wave = WaveAllocationLogRecord(
            wave_id="wave-sqlite-1",
            created_at=_NOW,
            symbol="BTC/USDT:USDT",
            side="LONG",
            approved=True,
            reference_price=Decimal("50000.12345678"),
            entry_side_liquidity_usdt=Decimal("250000.5"),
            exit_side_liquidity_usdt=Decimal("240000.25"),
            aggregate_liquidity_cap_usdt=Decimal("12000.0125"),
            total_desired_notional_usdt=Decimal("5000.0"),
            total_approved_notional_usdt=Decimal("5000.0"),
            total_approved_quantity=Decimal("0.1"),
            regime_label="TREND_UP",
            risk_multiplier=Decimal("0.75"),
        )
        store.append_wave_allocation(wave)

        tel = ExecutionTelemetry(
            wave_id="wave-sqlite-1",
            client_order_id="dtc1234567890abcdef123456789",
            account_id="acc_1",
            sleeve=StrategySleeve.SWING,
            symbol="BTC/USDT:USDT",
            side=OrderSide.LONG,
            outcome=ExecutionOutcome.FILLED,
            requested_quantity=Decimal("0.100"),
            filled_quantity=Decimal("0.100"),
            fill_ratio=Decimal(1),
            intended_price=Decimal("50000.123456789"),
            avg_fill_price=Decimal("50000.123456789"),
            mark_price_at_entry=Decimal("50001.5"),
            funding_rate_at_entry=Decimal("0.00012345"),
            spread_pct_at_submit=Decimal("0.0002"),
            realized_slippage_bps=Decimal(0),
            entry_role=ExecutionRole.MAKER,
            maker_assumed=True,
            estimated_fee_usdt=Decimal("1.0000024691"),
            submit_to_terminal_ms=120,
            sl_order_id="sl-1",
            sl_protected=True,
            recorded_at=_NOW,
        )
        store.append_execution_telemetry(tel)

        rec = vault.store_credential(
            account_id="acc_1",
            exchange_id="binanceusdm",
            api_key="KEY_SQLITE_123456",
            api_secret="SEC_SQLITE_123456",
            permissions=ExchangeApiPermissionSnapshot(
                exchange_id="binanceusdm",
                can_read=True,
                can_trade_futures=True,
                can_withdraw=False,
                ip_restricted=True,
                whitelisted_ips=("203.0.113.10/32",),
                verified_at=_NOW,
            ),
        )
        store.save_encrypted_credential(rec)
        store.mark_client_order_id_seen(tel.client_order_id, recorded_at=_NOW)
        store.save_state_json("breaker:global", {"tripped": True, "reason": "test"})
        store.backup_to(backup_file)

        # Verify SQLite immutability triggers block raw UPDATE and DELETE
        raw_conn = sqlite3.connect(str(db_file))
        try:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                raw_conn.execute("UPDATE execution_telemetry_log SET note = 'tampered'")
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                raw_conn.execute("DELETE FROM security_audit_log")
        finally:
            raw_conn.close()

    # Reopen from disk to prove full crash-restart survival and exact Decimal precision
    with SQLiteAuditStorage(db_file) as reopened:
        assert reopened.count_summary() == {
            "decisions": 1,
            "wave_allocations": 1,
            "execution_telemetry": 1,
            "security_events": 1,
        }
        loaded_tel = reopened.list_execution_telemetry(limit=10)
        assert loaded_tel[0].intended_price == Decimal("50000.123456789")
        assert loaded_tel[0].estimated_fee_usdt == Decimal("1.0000024691")
        assert "dtc1234567890abcdef123456789" in reopened.load_seen_client_order_ids()
        assert reopened.load_state_json("breaker:global") == {"tripped": True, "reason": "test"}
        loaded_creds = reopened.load_encrypted_credentials()
        assert len(loaded_creds) == 1
        assert loaded_creds[0].api_key_fingerprint == rec.api_key_fingerprint
        assert "KEY_SQLITE_123456" not in loaded_creds[0].model_dump_json()

    # Backup copy is independently valid and readable
    with SQLiteAuditStorage(backup_file) as bak:
        assert bak.count_summary()["execution_telemetry"] == 1


def test_single_instance_lock_and_localhost_port_probe(tmp_path: Path) -> None:
    lock_file = tmp_path / "dandelion.lock"
    lock_1 = SingleInstanceLock(lock_file)
    lock_2 = SingleInstanceLock(lock_file)

    with lock_1:
        assert lock_1.is_acquired is True
        with pytest.raises(InstanceAlreadyRunningError, match="already running"):
            lock_2.acquire()

    assert lock_1.is_acquired is False
    with lock_2:
        assert lock_2.is_acquired is True

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = int(occupied.getsockname()[1])
        assert is_localhost_port_free(busy_port) is False
    assert is_localhost_port_free(busy_port) is True