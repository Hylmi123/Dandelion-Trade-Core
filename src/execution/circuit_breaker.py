import logging
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from src.execution.live_models import ClockFn, ensure_utc, utc_now

logger = logging.getLogger(__name__)


class CircuitBreakerState(BaseModel):
    """Snapshot of global or per-account breaker status."""

    model_config = ConfigDict(frozen=True)

    scope: str
    tripped: bool
    reason: str | None = None
    consecutive_errors: int
    daily_drawdown_pct: Decimal
    trading_day_utc: date


class CircuitBreaker:
    """Non-discretionary breaker blocking new entries while still permitting cancel/reduce-only."""

    def __init__(
        self,
        *,
        max_consecutive_errors: int = 3,
        max_daily_drawdown_pct: Decimal = Decimal("0.05"),
        clock: ClockFn | None = None,
    ) -> None:
        self._max_consecutive_errors = max_consecutive_errors
        self._max_daily_drawdown_pct = max_daily_drawdown_pct
        self._clock: ClockFn = clock or utc_now

        today = ensure_utc(self._clock()).date()
        self._global_tripped = False
        self._global_reason: str | None = None
        self._global_errors = 0

        self._account_tripped: dict[str, str] = {}
        self._account_errors: dict[str, int] = {}
        self._day_start_equity: dict[str, Decimal] = {}
        self._account_drawdown: dict[str, Decimal] = {}
        self._trading_day: dict[str, date] = {}
        self._global_day: date = today

    def _roll_day_if_needed(self, account_id: str, current_equity: Decimal | None = None) -> None:
        today = ensure_utc(self._clock()).date()
        if self._trading_day.get(account_id) != today:
            self._trading_day[account_id] = today
            self._account_drawdown[account_id] = Decimal(0)
            if current_equity is not None and current_equity > Decimal(0):
                self._day_start_equity[account_id] = current_equity
        if self._global_day != today:
            self._global_day = today
            self._global_errors = 0

    def is_entry_allowed(self, account_id: str) -> tuple[bool, str | None]:
        if self._global_tripped:
            return False, f"GLOBAL circuit breaker tripped: {self._global_reason}"
        acc_reason = self._account_tripped.get(account_id)
        if acc_reason is not None:
            return False, f"Account '{account_id}' circuit breaker tripped: {acc_reason}"
        return True, None

    def trip_global(self, reason: str) -> None:
        self._global_tripped = True
        self._global_reason = reason
        logger.critical("Global circuit breaker tripped: %s", reason)

    def trip_account(self, account_id: str, reason: str) -> None:
        self._account_tripped[account_id] = reason
        logger.critical("Account circuit breaker tripped [account=%s]: %s", account_id, reason)

    def record_success(self, account_id: str) -> None:
        self._account_errors[account_id] = 0
        self._global_errors = 0

    def record_error(self, account_id: str, reason: str) -> None:
        self._roll_day_if_needed(account_id)
        acc_err = self._account_errors.get(account_id, 0) + 1
        self._account_errors[account_id] = acc_err
        self._global_errors += 1

        if acc_err >= self._max_consecutive_errors:
            self.trip_account(
                account_id,
                f"Reached {acc_err} consecutive execution errors (last: {reason}).",
            )
        if self._global_errors >= self._max_consecutive_errors * 2:
            self.trip_global(
                f"Reached {self._global_errors} global consecutive errors (last: {reason})."
            )

    def record_equity(self, account_id: str, current_equity: Decimal) -> None:
        if not current_equity.is_finite() or current_equity <= Decimal(0):
            raise ValueError(f"current_equity must be finite and > 0, got {current_equity!r}.")
        self._roll_day_if_needed(account_id, current_equity)
        start_eq = self._day_start_equity.setdefault(account_id, current_equity)
        drawdown = max(Decimal(0), (start_eq - current_equity) / start_eq)
        self._account_drawdown[account_id] = drawdown
        if drawdown >= self._max_daily_drawdown_pct:
            self.trip_account(
                account_id,
                f"Daily drawdown {drawdown:.4%} >= limit {self._max_daily_drawdown_pct:.4%}.",
            )

    def reset_account(self, account_id: str) -> None:
        self._account_tripped.pop(account_id, None)
        self._account_errors[account_id] = 0
        logger.info("Account circuit breaker reset [account=%s]: ENABLED", account_id)

    def reset_global(self) -> None:
        self._global_tripped = False
        self._global_reason = None
        self._global_errors = 0
        logger.info("Global circuit breaker reset: ENABLED")

    def get_account_state(self, account_id: str) -> CircuitBreakerState:
        today = ensure_utc(self._clock()).date()
        reason = self._account_tripped.get(account_id)
        return CircuitBreakerState(
            scope=account_id,
            tripped=reason is not None,
            reason=reason,
            consecutive_errors=self._account_errors.get(account_id, 0),
            daily_drawdown_pct=self._account_drawdown.get(account_id, Decimal(0)),
            trading_day_utc=self._trading_day.get(account_id, today),
        )