import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.circuit_breaker import CircuitBreaker
from src.execution.live_executor import ExecutionOutcome, LiveExecutorConfig, LiveOrderExecutor
from src.execution.live_helpers import extract_client_oid, normalize_status
from src.execution.multi_account_allocator import ScheduledBatchOrder, StrategySleeve
from src.execution.reconciliation import reconcile_account_state
from src.fees import ExecutionRole
from src.models.schemas import OrderbookLevel, OrderbookSnapshot, OrderSide
from src.security import (
    CredentialNotFoundError,
    CredentialVault,
    DecryptionError,
    ExchangeApiPermissionSnapshot,
    IPWhitelistError,
    KeyProviderError,
    LocalEnvKeyProvider,
    PolicyStaleError,
    SecretScrubbingFilter,
)

_NOW = datetime(2026, 12, 28, 11, 0, 0, tzinfo=UTC)


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance_ms(self, ms: int) -> None:
        self.now += timedelta(milliseconds=ms)


class _EdgeLiveClient:
    def __init__(
        self,
        *,
        create_seq: list[Mapping[str, object] | Exception] | None = None,
        fetch_seq: list[Mapping[str, object]] | None = None,
        open_orders: Sequence[Mapping[str, object]] = (),
        positions: Sequence[Mapping[str, object]] = (),
    ) -> None:
        self._create_seq = list(create_seq or [])
        self._fetch_seq = list(fetch_seq or [])
        self._open_orders = list(open_orders)
        self._positions = list(positions)
        self.canceled: list[str] = []

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        if self._create_seq:
            nxt = self._create_seq.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return {"id": "ok", "symbol": symbol, "status": "open", "filled": 0.0}

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        if self._fetch_seq:
            return self._fetch_seq.pop(0)
        return {"id": order_id, "symbol": symbol, "status": "canceled", "filled": 0.0}

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        self.canceled.append(order_id)
        return {"id": order_id, "symbol": symbol, "status": "canceled"}

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        return self._open_orders

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        return self._positions


def _meta() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT", base="BTC", quote="USDT", settle="USDT",
        contract_size=Decimal(1), quantity_step=Decimal("0.001"), price_tick=Decimal("0.1"),
    )


def _ob() -> ValidatedOrderbook:
    return ValidatedOrderbook(
        snapshot=OrderbookSnapshot(
            symbol="BTC/USDT:USDT", timestamp=_NOW,
            bids=(OrderbookLevel(price=50000.0, quantity=10.0),),
            asks=(OrderbookLevel(price=50005.0, quantity=10.0),),
        ),
        best_bid=Decimal(50000), best_ask=Decimal(50005),
        mid_price=Decimal("50002.5"), spread_pct=Decimal("0.0001"), age_ms=20,
    )


def _batch(side: OrderSide = OrderSide.SHORT) -> ScheduledBatchOrder:
    return ScheduledBatchOrder(
        wave_id="wave-edge", client_order_id="dtc0000000000abcdef012345678",
        account_id="acc_e", sleeve=StrategySleeve.SWING, symbol="BTC/USDT:USDT",
        side=side, batch_index=0, total_account_batches=1, sequence_order=0,
        quantity=Decimal("0.1"), reference_price=Decimal(50005),
        estimated_notional_usdt=Decimal("5000.5"), scheduled_delay_ms=0,
        entry_role=ExecutionRole.MAKER,
    )


def test_vault_provider_and_policy_edge_errors() -> None:
    with pytest.raises(KeyProviderError):
        LocalEnvKeyProvider({}, active_key_version="k1")
    with pytest.raises(KeyProviderError):
        LocalEnvKeyProvider({"k1": b"short"}, active_key_version="k1")
    with pytest.raises(KeyProviderError):
        LocalEnvKeyProvider.from_base64_keyring({"k1": "!!!bad!!!"}, active_key_version="k1")

    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    with pytest.raises(KeyProviderError):
        kms.wrap_key(b"too-short", aad=b"aad")
    with pytest.raises(DecryptionError):
        kms.unwrap_key(b"short", key_version="k1", aad=b"aad")
    with pytest.raises(DecryptionError):
        kms.unwrap_key(b"x" * 20, key_version="missing", aad=b"aad")

    vault = CredentialVault(kms, clock=lambda: _NOW)
    with pytest.raises(CredentialNotFoundError):
        vault.get_record("nope", "binanceusdm")

    with pytest.raises(PolicyStaleError, match="future"):
        vault.store_credential(
            account_id="a1", exchange_id="binanceusdm", api_key="KEY12345", api_secret="SEC12345",
            permissions=ExchangeApiPermissionSnapshot(
                exchange_id="binanceusdm", can_read=True, can_trade_futures=True,
                can_withdraw=False, ip_restricted=True, whitelisted_ips=("203.0.113.1/32",),
                verified_at=_NOW + timedelta(hours=2),
            ),
        )
    with pytest.raises(IPWhitelistError, match="Invalid IP"):
        vault.store_credential(
            account_id="a2", exchange_id="binanceusdm", api_key="KEY12345", api_secret="SEC12345",
            permissions=ExchangeApiPermissionSnapshot(
                exchange_id="binanceusdm", can_read=True, can_trade_futures=True,
                can_withdraw=False, ip_restricted=True, whitelisted_ips=("not-an-ip",),
                verified_at=_NOW,
            ),
        )

    filt = SecretScrubbingFilter()
    filt.register_secret("LONG_SECRET_KEY")
    filt.clear_secrets()
    assert filt._secrets == set()


async def test_live_executor_and_reconciliation_edge_paths() -> None:
    assert normalize_status("CANCELLED") == "canceled"
    assert normalize_status(123) == "unknown"
    assert extract_client_oid({"info": {"orderLinkId": "abc"}}) == "abc"
    assert extract_client_oid({}) is None

    clock = _FakeClock(_NOW)

    async def no_sleep(seconds: float) -> None:
        clock.advance_ms(int(seconds * 1000))

    # 1. Timeout unfilled returns TIMED_OUT_UNFILLED
    unfilled_client = _EdgeLiveClient(
        create_seq=[{"id": "u1", "status": "open", "filled": 0.0}],
        fetch_seq=[
            {"id": "u1", "status": "open", "filled": 0.0},
            {"id": "u1", "status": "canceled", "filled": 0.0},
        ],
    )
    exec_u = LiveOrderExecutor(
        LiveExecutorConfig(limit_order_timeout_ms=200, poll_interval_ms=100),
        clock=clock, sleep=no_sleep,
    )
    tel_u = await exec_u.execute_batch(
        unfilled_client, _batch(OrderSide.SHORT), metadata=_meta(), orderbook=_ob(),
        stop_loss_price=Decimal(51000),
    )
    assert tel_u.outcome == ExecutionOutcome.TIMED_OUT_UNFILLED

    # 2. Failed entry order records circuit-breaker error
    fail_client = _EdgeLiveClient(create_seq=[RuntimeError("fatal 500")])
    tel_f = await LiveOrderExecutor(clock=clock, sleep=no_sleep).execute_batch(
        fail_client, _batch(OrderSide.SHORT), metadata=_meta(), orderbook=_ob(),
        stop_loss_price=Decimal(51000),
    )
    assert tel_f.outcome == ExecutionOutcome.FAILED

    # 3. SL fails AND emergency close fails -> UNPROTECTED_CRITICAL
    crit_client = _EdgeLiveClient(
        create_seq=[
            {"id": "e1", "status": "closed", "filled": 0.1, "average": 50005.0},
            RuntimeError("SL rejected"),
            RuntimeError("emergency close rejected"),
        ]
    )
    exec_c = LiveOrderExecutor(
        LiveExecutorConfig(max_sl_retries=0), clock=clock, sleep=no_sleep
    )
    tel_c = await exec_c.execute_batch(
        crit_client, _batch(OrderSide.SHORT), metadata=_meta(), orderbook=_ob(),
        stop_loss_price=Decimal(51000),
    )
    assert tel_c.outcome == ExecutionOutcome.UNPROTECTED_CRITICAL
    assert tel_c.sl_protected is False

    # 4. TP failure still leaves order FILLED & sl_protected=True
    tp_fail_client = _EdgeLiveClient(
        create_seq=[
            {"id": "e2", "status": "closed", "filled": 0.1, "average": 50005.0},
            {"id": "sl2", "status": "open"},
            RuntimeError("TP post-only fail"),
        ]
    )
    tel_tp = await LiveOrderExecutor(clock=clock, sleep=no_sleep).execute_batch(
        tp_fail_client, _batch(OrderSide.SHORT), metadata=_meta(), orderbook=_ob(),
        stop_loss_price=Decimal(51000), take_profit_price=Decimal(49000),
    )
    assert tel_tp.outcome == ExecutionOutcome.FILLED
    assert tel_tp.sl_protected is True and tel_tp.tp_order_id is None

    # 5. Reconciliation reads info.reduceOnly="true" + stopPrice and respects symbols filter
    breaker = CircuitBreaker(clock=lambda: _NOW)
    recon_client = _EdgeLiveClient(
        positions=[{"symbol": "BTC/USDT:USDT", "contracts": 0.1, "side": "short"}],
        open_orders=[
            {
                "id": "sl-info", "symbol": "BTC/USDT:USDT", "stopPrice": 51000.0,
                "remaining": 0.1, "info": {"reduceOnly": "true"},
            },
            {
                "id": "skip-eth", "symbol": "ETH/USDT:USDT", "reduceOnly": True, "remaining": 1.0
            },
        ],
    )
    report = await reconcile_account_state(
        recon_client, "acc_r", breaker=breaker, clock=lambda: _NOW,
        cancel_orphan_protection_orders=False, symbols=("BTC/USDT:USDT",),
    )
    assert report.unprotected_positions == 0
    assert report.orphan_orders_canceled == 0