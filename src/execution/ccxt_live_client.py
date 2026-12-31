import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import cast

import ccxt

from src.adapters.ccxt_futures import create_ccxt_futures_client
from src.adapters.venue_drivers import (
    UnknownVenueDriverError,
    build_open_order_trigger_params,
    get_venue_capability,
)

logger = logging.getLogger(__name__)


class CCXTLiveOrderClient:
    """Bridges ccxt.async_support futures client to LiveOrderClientProtocol."""

    def __init__(
        self,
        exchange_id: str,
        *,
        api_key: str,
        api_secret: str,
        passphrase: str | None = None,
        env_mode: str = "mainnet",
        timeout_ms: int = 20_000,
    ) -> None:
        self._exchange_id = exchange_id.strip().lower()
        self._env_mode = env_mode.strip().lower()
        if self._env_mode not in ("mainnet", "demo", "sandbox"):
            raise ValueError(f"Unsupported env_mode '{env_mode}'.")

        self._client: object = create_ccxt_futures_client(
            self._exchange_id,
            api_key=api_key.strip(),
            secret=api_secret.strip(),
            password=None if passphrase is None else passphrase.strip(),
            demo_trading=self._env_mode == "demo",
            sandbox=self._env_mode == "sandbox",
            timeout_ms=timeout_ms,
        )
        try:
            profile = get_venue_capability(self._exchange_id)
            self._uses_algo_trigger = profile.uses_algo_trigger_orders
        except UnknownVenueDriverError:
            self._uses_algo_trigger = False

    @property
    def exchange_id(self) -> str:
        return self._exchange_id

    @property
    def env_mode(self) -> str:
        return self._env_mode

    async def sync_clock(self) -> None:
        """Synchronize CCXT internal clock offset to avoid timestamp/recvWindow rejections."""
        load_td = getattr(self._client, "load_time_difference", None)
        if callable(load_td):
            await cast(Callable[[], Awaitable[object]], load_td)()

    async def close(self) -> None:
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            await cast(Callable[[], Awaitable[object]], close_fn)()

    async def _call(self, method_name: str, *args: object, **kwargs: object) -> object:
        fn = getattr(self._client, method_name, None)
        if not callable(fn):
            raise TypeError(f"CCXT client missing callable method '{method_name}'.")
        return await cast(Callable[..., Awaitable[object]], fn)(*args, **kwargs)

    def _normalize_order_request(
        self,
        *,
        order_type: str,
        side: str,
        params: Mapping[str, object] | None,
    ) -> tuple[str, dict[str, object]]:
        norm_type = order_type.strip().lower()
        norm_side = side.strip().lower()
        out_params: dict[str, object] = dict(params or {})

        if norm_type != "stop_market":
            return norm_type, out_params

        trig = out_params.get("triggerPrice") or out_params.get("stopPrice")
        working = str(out_params.pop("workingType", "MARK_PRICE")).upper()

        if self._exchange_id == "binanceusdm":
            out_params.pop("triggerPrice", None)
            if trig is not None:
                out_params["stopPrice"] = trig
            out_params["workingType"] = working
            out_params.setdefault("trigger", True)
            return "STOP_MARKET", out_params

        if self._exchange_id == "bybit":
            out_params.pop("stopPrice", None)
            if trig is not None:
                out_params["triggerPrice"] = trig
            out_params["triggerDirection"] = 1 if norm_side == "buy" else 2
            out_params["triggerBy"] = "MarkPrice" if working == "MARK_PRICE" else "LastPrice"
            return "market", out_params

        if self._exchange_id == "okx":
            out_params.pop("stopPrice", None)
            if trig is not None:
                out_params["triggerPrice"] = trig
            out_params.setdefault("trigger", True)
            return "market", out_params

        out_params.pop("stopPrice", None)
        if trig is not None:
            out_params["triggerPrice"] = trig
        return "stop", out_params

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        mapped_type, mapped_params = self._normalize_order_request(
            order_type=order_type,
            side=side,
            params=params,
        )
        res = await self._call(
            "create_order",
            symbol,
            mapped_type,
            side.strip().lower(),
            amount,
            price,
            mapped_params,
        )
        if not isinstance(res, Mapping):
            raise TypeError("create_order() returned non-mapping response.")
        return res

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        res = await self._call("fetch_order", order_id, symbol, dict(params or {}))
        if not isinstance(res, Mapping):
            raise TypeError("fetch_order() returned non-mapping response.")
        return res

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        res = await self._call("cancel_order", order_id, symbol, dict(params or {}))
        if not isinstance(res, Mapping):
            return {"id": order_id, "status": "canceled"}
        return res

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
    ) -> Sequence[Mapping[str, object]]:
        merged: list[Mapping[str, object]] = []
        seen_ids: set[str] = set()

        regular = await self._call("fetch_open_orders", symbol)
        if isinstance(regular, Sequence) and not isinstance(regular, (str, bytes)):
            for row in regular:
                if isinstance(row, Mapping):
                    oid = row.get("id")
                    if oid is not None:
                        seen_ids.add(str(oid))
                    merged.append(row)

        if self._uses_algo_trigger:
            trig_params = build_open_order_trigger_params(self._exchange_id)
            if trig_params:
                try:
                    trig_rows = await self._call(
                        "fetch_open_orders",
                        symbol,
                        None,
                        None,
                        trig_params,
                    )
                    if isinstance(trig_rows, Sequence) and not isinstance(trig_rows, (str, bytes)):
                        for row in trig_rows:
                            if not isinstance(row, Mapping):
                                continue
                            oid = row.get("id")
                            if oid is not None and str(oid) in seen_ids:
                                continue
                            if oid is not None:
                                seen_ids.add(str(oid))
                            merged.append(row)
                except (
                    ccxt.BaseError,
                    OSError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                    KeyError,
                ) as exc:
                    logger.warning(
                        "Trigger open orders query skipped [exch=%s]: %s",
                        self._exchange_id,
                        type(exc).__name__,
                    )
        return tuple(merged)

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        sym_arg = list(symbols) if symbols else None
        raw = await self._call("fetch_positions", sym_arg)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            return ()
        return tuple(row for row in raw if isinstance(row, Mapping))