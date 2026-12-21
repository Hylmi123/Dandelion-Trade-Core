from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.execution.live_executor import ExecutionTelemetry
from src.security.vault import VaultAuditEvent, VaultAuditSinkProtocol


class AppendOnlyViolationError(Exception):
    """Raised when attempting to overwrite or delete an immutable audit record."""


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class DecisionLogRecord(BaseModel):
    """Immutable persistence representation of a deterministic SignalDecision."""

    model_config = ConfigDict(frozen=True)

    decision_id: UUID
    timestamp: datetime
    market_type: str
    symbol: str
    regime: str
    action: str
    total_score: Decimal
    activation_threshold: Decimal
    breakdown_json: str
    rejection_reason: str | None = None

    @field_validator("timestamp")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "DecisionLogRecord.timestamp")


class WaveAllocationLogRecord(BaseModel):
    """Immutable persistence representation of a multi-account wave allocation."""

    model_config = ConfigDict(frozen=True)

    wave_id: str = Field(..., min_length=2)
    created_at: datetime
    symbol: str
    side: str | None = None
    approved: bool
    reference_price: Decimal
    entry_side_liquidity_usdt: Decimal
    exit_side_liquidity_usdt: Decimal
    aggregate_liquidity_cap_usdt: Decimal
    total_desired_notional_usdt: Decimal
    total_approved_notional_usdt: Decimal
    total_approved_quantity: Decimal
    regime_label: str
    risk_multiplier: Decimal
    rejection_reason: str | None = None

    @field_validator("created_at")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "WaveAllocationLogRecord.created_at")


class AuditStorageProtocol(Protocol):
    """Append-only persistence contract implemented by InMemory or TimescaleDB adapters."""

    def append_decision(self, record: DecisionLogRecord) -> None: ...

    def append_wave_allocation(self, record: WaveAllocationLogRecord) -> None: ...

    def append_execution_telemetry(self, record: ExecutionTelemetry) -> None: ...

    def append_security_event(self, event: VaultAuditEvent) -> None: ...

    def list_execution_telemetry(self, *, limit: int = 100) -> tuple[ExecutionTelemetry, ...]: ...

    def list_security_events(self, *, limit: int = 100) -> tuple[VaultAuditEvent, ...]: ...

    def count_summary(self) -> dict[str, int]: ...


class InMemoryAuditStorage:
    """Append-only in-memory audit store for dev, tests, and local dry-runs."""

    def __init__(self) -> None:
        self._decisions: list[DecisionLogRecord] = []
        self._decision_ids: set[UUID] = set()
        self._waves: list[WaveAllocationLogRecord] = []
        self._wave_ids: set[str] = set()
        self._executions: list[ExecutionTelemetry] = []
        self._exec_ids: set[str] = set()
        self._security_events: list[VaultAuditEvent] = []
        self._sec_event_ids: set[UUID] = set()

    def append_decision(self, record: DecisionLogRecord) -> None:
        if record.decision_id in self._decision_ids:
            raise AppendOnlyViolationError(
                f"Duplicate immutable decision_id '{record.decision_id}'."
            )
        self._decision_ids.add(record.decision_id)
        self._decisions.append(record)

    def append_wave_allocation(self, record: WaveAllocationLogRecord) -> None:
        if record.wave_id in self._wave_ids:
            raise AppendOnlyViolationError(f"Duplicate immutable wave_id '{record.wave_id}'.")
        self._wave_ids.add(record.wave_id)
        self._waves.append(record)

    def append_execution_telemetry(self, record: ExecutionTelemetry) -> None:
        if record.client_order_id in self._exec_ids:
            raise AppendOnlyViolationError(
                f"Duplicate immutable client_order_id '{record.client_order_id}'."
            )
        self._exec_ids.add(record.client_order_id)
        self._executions.append(record)

    def append_security_event(self, event: VaultAuditEvent) -> None:
        if event.event_id in self._sec_event_ids:
            raise AppendOnlyViolationError(f"Duplicate immutable event_id '{event.event_id}'.")
        self._sec_event_ids.add(event.event_id)
        self._security_events.append(event)

    def list_execution_telemetry(self, *, limit: int = 100) -> tuple[ExecutionTelemetry, ...]:
        bounded = max(1, min(limit, 200))
        return tuple(reversed(self._executions[-bounded:]))

    def list_security_events(self, *, limit: int = 100) -> tuple[VaultAuditEvent, ...]:
        bounded = max(1, min(limit, 200))
        return tuple(reversed(self._security_events[-bounded:]))

    def count_summary(self) -> dict[str, int]:
        return {
            "decisions": len(self._decisions),
            "wave_allocations": len(self._waves),
            "execution_telemetry": len(self._executions),
            "security_events": len(self._security_events),
        }


class StorageAuditSinkAdapter(VaultAuditSinkProtocol):
    """Bridges CredentialVault audit events directly into AuditStorageProtocol."""

    def __init__(self, storage: AuditStorageProtocol) -> None:
        self._storage = storage

    def record(self, event: VaultAuditEvent) -> None:
        self._storage.append_security_event(event)