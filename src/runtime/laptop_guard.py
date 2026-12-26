import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_models import LiveOrderClientProtocol
from src.execution.reconciliation import reconcile_account_state

ClockFn = Callable[[], datetime]
_MAC_PCT_RE = re.compile(r"(\d{1,3})%")


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class BatteryStatus(BaseModel):
    """Cross-platform laptop battery telemetry snapshot."""

    model_config = ConfigDict(frozen=True)

    percent: int | None = Field(default=None, ge=0, le=100)
    is_charging: bool | None = None
    is_critical: bool = False
    source: str = "unavailable"


BatteryReaderFn = Callable[[int], BatteryStatus]


class LaptopSafetyConfig(BaseModel):
    """Thresholds controlling laptop battery throttling and safe-close behavior."""

    model_config = ConfigDict(frozen=True)

    min_battery_pct: int = Field(default=15, ge=5, le=50)
    warn_battery_pct: int = Field(default=25, ge=10, le=70)
    pause_on_critical_battery: bool = True

    @model_validator(mode="after")
    def _validate_thresholds(self) -> "LaptopSafetyConfig":
        if self.warn_battery_pct < self.min_battery_pct:
            raise ValueError("warn_battery_pct must be >= min_battery_pct.")
        return self


class SafeCloseReport(BaseModel):
    """Result emitted after canceling resting entry orders and verifying SL protection."""

    model_config = ConfigDict(frozen=True)

    checked_at_utc: datetime
    safe_to_close: bool
    pending_entries_canceled: int = Field(..., ge=0)
    open_positions_checked: int = Field(..., ge=0)
    unprotected_positions: int = Field(..., ge=0)
    battery: BatteryStatus
    entries_paused: bool
    banner_id: str
    banner_en: str
    details: tuple[str, ...] = ()


def _make_battery_status(
    *,
    percent: int | None,
    is_charging: bool | None,
    min_battery_pct: int,
    source: str,
) -> BatteryStatus:
    clamped = None if percent is None else max(0, min(100, percent))
    is_critical = (
        clamped is not None
        and is_charging is not True
        and clamped < min_battery_pct
    )
    return BatteryStatus(
        percent=clamped,
        is_charging=is_charging,
        is_critical=is_critical,
        source=source,
    )


def _read_linux_battery(min_battery_pct: int) -> BatteryStatus:
    power_root = Path("/sys/class/power_supply")
    if not power_root.exists():
        return _make_battery_status(
            percent=None,
            is_charging=None,
            min_battery_pct=min_battery_pct,
            source="unavailable",
        )
    for entry in sorted(power_root.glob("BAT*")):
        cap_file = entry / "capacity"
        status_file = entry / "status"
        if not cap_file.exists():
            continue
        try:
            pct = int(cap_file.read_text(encoding="utf-8").strip())
            raw_status = (
                status_file.read_text(encoding="utf-8").strip().lower()
                if status_file.exists()
                else ""
            )
            charging = raw_status in ("charging", "full") if raw_status else None
            return _make_battery_status(
                percent=pct,
                is_charging=charging,
                min_battery_pct=min_battery_pct,
                source="linux_sysfs",
            )
        except (OSError, ValueError):
            continue
    return _make_battery_status(
        percent=None,
        is_charging=None,
        min_battery_pct=min_battery_pct,
        source="unavailable",
    )


def _read_macos_battery(min_battery_pct: int) -> BatteryStatus:
    try:
        proc = subprocess.run(
            ["pmset", "-g", "batt"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return _make_battery_status(
            percent=None,
            is_charging=None,
            min_battery_pct=min_battery_pct,
            source="unavailable",
        )
    output = proc.stdout or ""
    match = _MAC_PCT_RE.search(output)
    if match is None:
        return _make_battery_status(
            percent=None,
            is_charging=None,
            min_battery_pct=min_battery_pct,
            source="unavailable",
        )
    lower = output.lower()
    charging = "ac power" in lower or ("charging" in lower and "discharging" not in lower)
    return _make_battery_status(
        percent=int(match.group(1)),
        is_charging=charging,
        min_battery_pct=min_battery_pct,
        source="macos_pmset",
    )


def read_system_battery_status(min_battery_pct: int = 15) -> BatteryStatus:
    """Read battery percentage and charging status cleanly across Windows, macOS, and Linux."""
    if sys.platform == "win32":
        import ctypes

        class _SystemPowerStatus(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = _SystemPowerStatus()
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
        if not ok or status.BatteryLifePercent == 255:
            return _make_battery_status(
                percent=None,
                is_charging=None,
                min_battery_pct=min_battery_pct,
                source="unavailable",
            )
        charging = True if status.ACLineStatus == 1 else (False if status.ACLineStatus == 0 else None)
        return _make_battery_status(
            percent=int(status.BatteryLifePercent),
            is_charging=charging,
            min_battery_pct=min_battery_pct,
            source="windows_api",
        )
    if sys.platform == "darwin":
        return _read_macos_battery(min_battery_pct)
    return _read_linux_battery(min_battery_pct)


class KeepAwakeController:
    """Prevents laptop sleep while an active trading session is running."""

    def __init__(
        self,
        *,
        on_activate: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
    ) -> None:
        self._on_activate = on_activate
        self._on_release = on_release
        self._active = False
        self._mac_proc: subprocess.Popen[bytes] | None = None

    @property
    def active(self) -> bool:
        return self._active

    def activate(self) -> None:
        if self._active:
            return
        if self._on_activate is not None:
            self._on_activate()
            self._active = True
            return

        if sys.platform == "win32":
            import ctypes

            es_continuous = 0x80000000
            es_system_required = 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)
        elif sys.platform == "darwin":
            try:
                self._mac_proc = subprocess.Popen(["caffeinate", "-i"])
            except OSError:
                self._mac_proc = None
        self._active = True

    def release(self) -> None:
        if not self._active:
            return
        self._active = False
        if self._on_release is not None:
            self._on_release()
            return

        if sys.platform == "win32":
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        elif self._mac_proc is not None:
            self._mac_proc.terminate()
            self._mac_proc = None

    def __enter__(self) -> Self:
        self.activate()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


class LaptopSafetyGuard:
    """Coordinates battery protection and Safe-to-Close-Laptop shutdown checks."""

    def __init__(
        self,
        config: LaptopSafetyConfig | None = None,
        *,
        battery_reader: BatteryReaderFn | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._config = config or LaptopSafetyConfig()
        self._battery_reader: BatteryReaderFn = battery_reader or read_system_battery_status
        self._clock: ClockFn = clock or _utc_now

    @property
    def config(self) -> LaptopSafetyConfig:
        return self._config

    def evaluate_battery(self) -> BatteryStatus:
        return self._battery_reader(self._config.min_battery_pct)

    def enforce_battery_guard(
        self,
        breaker: CircuitBreaker,
        *,
        account_id: str | None = None,
    ) -> tuple[BatteryStatus, bool]:
        """Pause new entries if laptop battery is critically low and discharging."""
        status = self.evaluate_battery()
        if status.is_critical and self._config.pause_on_critical_battery:
            reason = f"Laptop battery critical ({status.percent}% discharging)"
            if account_id is None:
                breaker.trip_global(reason)
            else:
                breaker.trip_account(account_id, reason)
            return status, True
        return status, False

    async def prepare_safe_close(
        self,
        client: LiveOrderClientProtocol,
        *,
        account_id: str,
        breaker: CircuitBreaker,
        symbols: Sequence[str] | None = None,
    ) -> SafeCloseReport:
        """Cancel unfilled entry orders, verify server-side SL protection, and emit safe banner."""
        now_utc = _ensure_utc(self._clock(), "clock()")
        battery = self.evaluate_battery()
        breaker.trip_account(account_id, "Safe-close requested (no new entries).")

        target_symbols: Sequence[str | None] = symbols if symbols else (None,)
        canceled = 0
        details: list[str] = []

        for sym in target_symbols:
            open_orders = await client.fetch_open_orders(sym)
            for order in open_orders:
                if order.get("reduceOnly") is True:
                    continue
                oid = order.get("id")
                ord_sym = order.get("symbol") or sym
                if oid is not None and isinstance(ord_sym, str):
                    await client.cancel_order(str(oid), ord_sym)
                    canceled += 1

        recon = await reconcile_account_state(
            client,
            account_id,
            breaker=breaker,
            clock=lambda: now_utc,
            symbols=symbols,
        )
        safe = recon.unprotected_positions == 0

        if canceled > 0:
            details.append(f"Canceled {canceled} resting entry order(s).")
        if recon.orphan_orders_canceled > 0:
            details.append(f"Cleaned {recon.orphan_orders_canceled} orphan protection order(s).")
        if not safe:
            details.append(
                f"Detected {recon.unprotected_positions} unprotected/mismatched position(s)."
            )

        banner_id = (
            "AMAN UNTUK TUTUP LAPTOP"
            if safe
            else f"JANGAN TUTUP LAPTOP — {recon.unprotected_positions} POSISI BELUM TERLINDUNGI SL"
        )
        banner_en = (
            "SAFE TO CLOSE LAPTOP"
            if safe
            else f"DO NOT CLOSE — {recon.unprotected_positions} UNPROTECTED POSITION(S)"
        )
        return SafeCloseReport(
            checked_at_utc=now_utc,
            safe_to_close=safe,
            pending_entries_canceled=canceled,
            open_positions_checked=recon.positions_checked,
            unprotected_positions=recon.unprotected_positions,
            battery=battery,
            entries_paused=True,
            banner_id=banner_id,
            banner_en=banner_en,
            details=tuple(details),
        )