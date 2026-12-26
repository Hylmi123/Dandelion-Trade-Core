from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import pytest

from src.execution.circuit_breaker import CircuitBreaker
from src.runtime import (
    BatteryStatus,
    KeepAwakeController,
    LaptopSafetyConfig,
    LaptopSafetyGuard,
    read_system_battery_status,
)

_NOW = datetime(2026, 12, 26, 11, 45, 0, tzinfo=UTC)


class _FakeSafetyClient:
    def __init__(
        self,
        *,
        positions: Sequence[Mapping[str, object]],
        open_orders: Sequence[Mapping[str, object]],
    ) -> None:
        self._positions = list(positions)
        self._open_orders = list(open_orders)
        self.canceled_ids: list[str] = []

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": "unused", "symbol": symbol, "status": "open", "filled": 0.0}

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        return {"id": order_id, "symbol": symbol, "status": "open", "filled": 0.0}

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        self.canceled_ids.append(order_id)
        return {"id": order_id, "symbol": symbol, "status": "canceled"}

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        if symbol is None:
            return self._open_orders
        return [o for o in self._open_orders if o.get("symbol") == symbol]

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        return self._positions


def test_keep_awake_and_battery_guard() -> None:
    events: list[str] = []
    ctrl = KeepAwakeController(
        on_activate=lambda: events.append("on"),
        on_release=lambda: events.append("off"),
    )
    with ctrl:
        assert ctrl.active is True
    assert ctrl.active is False
    assert events == ["on", "off"]

    # System reader must never crash even on headless CI containers without battery
    sys_bat = read_system_battery_status(15)
    assert sys_bat.source in ("windows_api", "linux_sysfs", "macos_pmset", "unavailable")

    # Charging at 10% is NOT critical
    breaker_ok = CircuitBreaker(clock=lambda: _NOW)
    guard_charge = LaptopSafetyGuard(
        battery_reader=lambda _min: BatteryStatus(
            percent=10,
            is_charging=True,
            is_critical=False,
            source="mock",
        ),
        clock=lambda: _NOW,
    )
    _, tripped_charge = guard_charge.enforce_battery_guard(breaker_ok, account_id="acc_1")
    assert tripped_charge is False
    assert breaker_ok.is_entry_allowed("acc_1")[0] is True

    # Discharging at 10% trips circuit breaker
    breaker_low = CircuitBreaker(clock=lambda: _NOW)
    guard_low = LaptopSafetyGuard(
        battery_reader=lambda _min: BatteryStatus(
            percent=10,
            is_charging=False,
            is_critical=True,
            source="mock",
        ),
        clock=lambda: _NOW,
    )
    _, tripped_low = guard_low.enforce_battery_guard(breaker_low, account_id="acc_1")
    assert tripped_low is True
    assert breaker_low.is_entry_allowed("acc_1")[0] is False

    with pytest.raises(ValueError, match="warn_battery_pct"):
        LaptopSafetyConfig(min_battery_pct=25, warn_battery_pct=15)


async def test_prepare_safe_close_reports_safe_and_unsafe_states() -> None:
    guard = LaptopSafetyGuard(
        battery_reader=lambda _min: BatteryStatus(
            percent=60,
            is_charging=False,
            is_critical=False,
            source="mock",
        ),
        clock=lambda: _NOW,
    )

    # Case 1: Protected position + resting entry -> entry canceled, SL preserved -> SAFE
    safe_client = _FakeSafetyClient(
        positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.1, "side": "long"}],
        open_orders=[
            {"id": "entry-1", "symbol": "BTC/USDT:USDT", "reduceOnly": False, "amount": 0.05},
            {
                "id": "sl-1",
                "symbol": "BTC/USDT:USDT",
                "type": "stop_market",
                "reduceOnly": True,
                "remaining": 0.1,
            },
        ],
    )
    safe_breaker = CircuitBreaker(clock=lambda: _NOW)
    report_safe = await guard.prepare_safe_close(
        safe_client,
        account_id="acc_1",
        breaker=safe_breaker,
    )
    assert safe_client.canceled_ids == ["entry-1"]
    assert report_safe.pending_entries_canceled == 1
    assert report_safe.safe_to_close is True
    assert report_safe.banner_id == "AMAN UNTUK TUTUP LAPTOP"

    # Case 2: Unprotected open position -> DO NOT CLOSE
    unsafe_client = _FakeSafetyClient(
        positions=[{"symbol": "ETH/USDT:USDT", "contracts": 1.0, "side": "long"}],
        open_orders=[],
    )
    unsafe_breaker = CircuitBreaker(clock=lambda: _NOW)
    report_unsafe = await guard.prepare_safe_close(
        unsafe_client,
        account_id="acc_1",
        breaker=unsafe_breaker,
    )
    assert report_unsafe.safe_to_close is False
    assert "JANGAN TUTUP LAPTOP" in report_unsafe.banner_id
    assert "DO NOT CLOSE" in report_unsafe.banner_en