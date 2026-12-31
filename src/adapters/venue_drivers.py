from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class UnknownVenueDriverError(KeyError):
    """Raised when no VenueCapabilityProfile is registered for an exchange_id."""


class AuthScheme(str, Enum):
    """API authentication schemes supported across target perpetual futures venues."""

    HMAC_SHA256 = "HMAC_SHA256"
    ED25519 = "ED25519"
    RSA = "RSA"
    CDP_JWT = "CDP_JWT"


class VenueCapabilityProfile(BaseModel):
    """2026 operational quirks, security rules, and WS endpoints for one perpetual exchange."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    display_name: str = Field(..., min_length=2)
    region_cluster: str
    requires_passphrase: bool = False
    supported_auth_schemes: tuple[AuthScheme, ...]
    recommended_auth_scheme: AuthScheme
    requires_one_way_mode_for_reduce_only: bool = True
    uses_algo_trigger_orders: bool = False
    trigger_query_params: tuple[tuple[str, bool | str], ...] = ()
    demo_uses_enable_demo_trading: bool = False
    has_native_sandbox: bool = True
    orderbook_qty_is_contracts: bool = False
    deduplicate_ws_filled_events: bool = False
    supports_dead_man_switch: bool = False
    ws_public_url: str | None = None
    ws_market_url: str | None = None
    ws_private_url: str | None = None
    default_route_param: str | None = None
    ip_whitelist_mandatory: bool = True
    key_expiry_days_without_ip: int | None = None
    onboarding_checklist: tuple[str, ...] = ()
    api_quirk_notes: tuple[str, ...] = ()


class ClockOffsetState(BaseModel):
    """NTP-lite offset between local laptop clock and exchange server time."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str
    offset_ms: int
    rtt_ms: int = Field(..., ge=0)
    is_skew_warning: bool
    is_skew_critical: bool
    synced_at_utc: datetime


class UserFriendlyErrorHint(BaseModel):
    """Human-readable error diagnosis safe to display in the Local Web UI (no secrets)."""

    model_config = ConfigDict(frozen=True)

    error_code: str
    title: str
    action_hint: str
    retryable: bool


class ServerTimeClientProtocol(Protocol):
    """Minimal async protocol for fetching exchange server time in epoch milliseconds."""

    async def fetch_time(self) -> int: ...


_VENUE_PROFILES: dict[str, VenueCapabilityProfile] = {
    "binanceusdm": VenueCapabilityProfile(
        exchange_id="binanceusdm",
        display_name="Binance USDS-M Futures",
        region_cluster="aws-tokyo-apne1",
        requires_passphrase=False,
        supported_auth_schemes=(AuthScheme.ED25519, AuthScheme.RSA, AuthScheme.HMAC_SHA256),
        recommended_auth_scheme=AuthScheme.ED25519,
        requires_one_way_mode_for_reduce_only=True,
        uses_algo_trigger_orders=True,
        trigger_query_params=(("trigger", True),),
        demo_uses_enable_demo_trading=True,
        has_native_sandbox=True,
        orderbook_qty_is_contracts=False,
        deduplicate_ws_filled_events=False,
        supports_dead_man_switch=False,
        ws_public_url="wss://fstream.binance.com/public/ws",
        ws_market_url="wss://fstream.binance.com/market/ws",
        ws_private_url="wss://fstream.binance.com/private/ws",
        ip_whitelist_mandatory=True,
        key_expiry_days_without_ip=None,
        onboarding_checklist=(
            "Aktifkan akun USDS-M Futures terlebih dahulu sebelum membuat API key.",
            "Set Position Mode ke One-Way Mode dan Asset Mode ke Single-Asset Mode.",
            "Centang Enable Reading + Enable Futures saja (matikan Withdraw & Transfer).",
            "Wajib aktifkan IP Whitelist ke IPv4 publik saat ini.",
        ),
        api_quirk_notes=(
            "STOP_MARKET / TP conditional orders use /fapi/v1/algoOrder (pass trigger=True).",
            "WS URL split into /public (@depth), /market (@aggTrade/@markPrice), and /private.",
            "Demo mode uses enable_demo_trading(True) on demo.binance.com.",
        ),
    ),
    "bybit": VenueCapabilityProfile(
        exchange_id="bybit",
        display_name="Bybit USDT Perpetual",
        region_cluster="aws-tokyo-apne1-az4",
        requires_passphrase=False,
        supported_auth_schemes=(AuthScheme.HMAC_SHA256, AuthScheme.RSA),
        recommended_auth_scheme=AuthScheme.HMAC_SHA256,
        requires_one_way_mode_for_reduce_only=True,
        uses_algo_trigger_orders=False,
        trigger_query_params=(),
        demo_uses_enable_demo_trading=False,
        has_native_sandbox=True,
        orderbook_qty_is_contracts=False,
        deduplicate_ws_filled_events=True,
        supports_dead_man_switch=False,
        ws_public_url="wss://stream.bybit.com/v5/public/linear",
        ws_private_url="wss://stream.bybit.com/v5/private",
        ip_whitelist_mandatory=True,
        key_expiry_days_without_ip=90,
        onboarding_checklist=(
            "Gunakan akun Unified Trading dan set Position Mode ke One-Way Mode.",
            "Berikan izin Read + Trade Derivatives saja (matikan Withdraw).",
            "Wajib IP Whitelist agar API key tidak kedaluwarsa otomatis setelah 90 hari.",
            "Catatan biaya: diskon token MNT tidak berlaku untuk order API/bot.",
        ),
        api_quirk_notes=(
            "Matching engine migrated to AWS Tokyo (apne1-az4) in Nov 2026.",
            "Cancel-vs-fill WS can emit duplicate Filled events; deduplicate by order_id.",
            "MNT fee discount is NOT eligible for API orders.",
        ),
    ),
    "okx": VenueCapabilityProfile(
        exchange_id="okx",
        display_name="OKX Perpetual Swap",
        region_cluster="aws-tokyo-apne1",
        requires_passphrase=True,
        supported_auth_schemes=(AuthScheme.HMAC_SHA256,),
        recommended_auth_scheme=AuthScheme.HMAC_SHA256,
        requires_one_way_mode_for_reduce_only=True,
        uses_algo_trigger_orders=True,
        trigger_query_params=(("trigger", True),),
        demo_uses_enable_demo_trading=False,
        has_native_sandbox=True,
        orderbook_qty_is_contracts=True,
        deduplicate_ws_filled_events=False,
        supports_dead_man_switch=False,
        ws_public_url="wss://ws.okx.com/ws/v5/public",
        ws_private_url="wss://ws.okx.com/ws/v5/private",
        ip_whitelist_mandatory=True,
        key_expiry_days_without_ip=14,
        onboarding_checklist=(
            "Simpan passphrase API dengan aman (wajib selain API key & secret).",
            "Berikan izin Read + Trade saja (matikan Withdraw).",
            "Wajib IP Whitelist agar key tidak terhapus setelah 14 hari inaktif.",
            "Gunakan port 443 (port 8443 sudah dipensiunkan per 31 Okt 2026).",
        ),
        api_quirk_notes=(
            "WS port 8443 retired Oct 31, 2026; use wss://ws.okx.com/ws/v5/* on port 443.",
            "Orderbook and liquidation quantities are in contracts (multiply by ctVal).",
            "Liquidation feeds can arrive delayed; track event_time vs received_time.",
        ),
    ),
    "coinbaseinternational": VenueCapabilityProfile(
        exchange_id="coinbaseinternational",
        display_name="Coinbase International Perps",
        region_cluster="global-deribit-gateway",
        requires_passphrase=False,
        supported_auth_schemes=(AuthScheme.CDP_JWT, AuthScheme.ED25519),
        recommended_auth_scheme=AuthScheme.CDP_JWT,
        requires_one_way_mode_for_reduce_only=True,
        uses_algo_trigger_orders=False,
        trigger_query_params=(),
        demo_uses_enable_demo_trading=False,
        has_native_sandbox=True,
        orderbook_qty_is_contracts=False,
        deduplicate_ws_filled_events=False,
        supports_dead_man_switch=False,
        default_route_param="auto",
        ip_whitelist_mandatory=True,
        key_expiry_days_without_ip=None,
        onboarding_checklist=(
            "Gunakan CDP API key (Ed25519/ES256 JWT) dengan izin Read + Trade portfolio.",
            "Pastikan akun memenuhi syarat yurisdiksi Coinbase International (non-US).",
            "Periksa fee tier aktual di Cost Gate (hindari tier ritel berbiaya tinggi).",
        ),
        api_quirk_notes=(
            "Advanced Trade INTX perp routing retired Oct 1, 2026; routed via Deribit gateway.",
            "Pass params.route ('auto', 'deribit', or 'coinbase') via CCXT options.",
            "Watch tighter private/public REST rate limits compared to Binance.",
        ),
    ),
    "krakenfutures": VenueCapabilityProfile(
        exchange_id="krakenfutures",
        display_name="Kraken Futures",
        region_cluster="eu-uk",
        requires_passphrase=False,
        supported_auth_schemes=(AuthScheme.HMAC_SHA256,),
        recommended_auth_scheme=AuthScheme.HMAC_SHA256,
        requires_one_way_mode_for_reduce_only=True,
        uses_algo_trigger_orders=False,
        trigger_query_params=(),
        demo_uses_enable_demo_trading=False,
        has_native_sandbox=True,
        orderbook_qty_is_contracts=False,
        deduplicate_ws_filled_events=False,
        supports_dead_man_switch=True,
        ws_public_url="wss://futures.kraken.com/ws/v1",
        ws_private_url="wss://futures.kraken.com/ws/v1",
        ip_whitelist_mandatory=True,
        key_expiry_days_without_ip=None,
        onboarding_checklist=(
            "Buat API key terpisah khusus Kraken Futures (berbeda dari Kraken Spot).",
            "Aktifkan izin Full Access Futures Trade saja (nonaktifkan Withdraw).",
            "Dukung fitur dead-man's switch (cancelAllOrdersAfter) untuk keamanan putus koneksi.",
        ),
        api_quirk_notes=(
            "Unified WebSocket API launched Dec 17, 2026 (low-latency market + private + batch).",
            "API key scope is strictly separated from Kraken Spot (kraken vs krakenfutures).",
            "Supports native cancelAllOrdersAfter dead-man's switch.",
        ),
    ),
}


def get_venue_capability(exchange_id: str) -> VenueCapabilityProfile:
    """Lookup 2026 capability profile by CCXT exchange_id."""
    key = exchange_id.strip().lower()
    profile = _VENUE_PROFILES.get(key)
    if profile is None:
        supported = ", ".join(sorted(_VENUE_PROFILES.keys()))
        raise UnknownVenueDriverError(
            f"Unsupported exchange_id '{exchange_id}'. Supported: {supported}."
        )
    return profile


def list_supported_venues() -> tuple[VenueCapabilityProfile, ...]:
    """Return all registered v2.0 perpetual futures venue profiles sorted by exchange_id."""
    return tuple(_VENUE_PROFILES[key] for key in sorted(_VENUE_PROFILES.keys()))


def build_open_order_trigger_params(exchange_id: str) -> dict[str, object]:
    """Return CCXT fetch_open_orders params needed to read conditional/algo SL orders."""
    profile = get_venue_capability(exchange_id)
    return {key: val for key, val in profile.trigger_query_params}


def build_ccxt_client_options(
    exchange_id: str,
    *,
    route: str | None = None,
) -> dict[str, object]:
    """Build normalized CCXT `options` dict enforcing perpetual swap isolation."""
    profile = get_venue_capability(exchange_id)
    options: dict[str, object] = {"defaultType": "swap"}
    chosen_route = route if route is not None else profile.default_route_param
    if chosen_route is not None:
        options["route"] = chosen_route
    return options


class ClockOffsetSynchronizer:
    """Tracks per-exchange clock skew so laptop drift never breaks HMAC/JWT signing."""

    def __init__(
        self,
        *,
        warn_skew_ms: int = 1_500,
        critical_skew_ms: int = 5_000,
    ) -> None:
        if warn_skew_ms <= 0 or critical_skew_ms <= warn_skew_ms:
            raise ValueError("Require 0 < warn_skew_ms < critical_skew_ms.")
        self._warn_skew_ms = warn_skew_ms
        self._critical_skew_ms = critical_skew_ms
        self._states: dict[str, ClockOffsetState] = {}

    def get_state(self, exchange_id: str) -> ClockOffsetState | None:
        return self._states.get(exchange_id.strip().lower())

    def update_from_exchange_time(
        self,
        exchange_id: str,
        *,
        exchange_server_time_ms: int,
        local_before_ms: int,
        local_after_ms: int,
        synced_at_utc: datetime | None = None,
    ) -> ClockOffsetState:
        """Compute RTT-compensated clock offset: server_time - estimated_local_midpoint."""
        key = exchange_id.strip().lower()
        rtt_ms = max(0, local_after_ms - local_before_ms)
        local_mid_ms = local_before_ms + (rtt_ms // 2)
        offset_ms = exchange_server_time_ms - local_mid_ms
        abs_offset = abs(offset_ms)
        state = ClockOffsetState(
            exchange_id=key,
            offset_ms=offset_ms,
            rtt_ms=rtt_ms,
            is_skew_warning=abs_offset >= self._warn_skew_ms,
            is_skew_critical=abs_offset >= self._critical_skew_ms,
            synced_at_utc=(synced_at_utc or datetime.now(tz=UTC)).astimezone(UTC),
        )
        self._states[key] = state
        return state

    def adjusted_now_utc(
        self,
        exchange_id: str,
        *,
        local_now_utc: datetime | None = None,
    ) -> datetime:
        """Return local UTC time shifted by the latest measured exchange offset."""
        base = (local_now_utc or datetime.now(tz=UTC)).astimezone(UTC)
        state = self.get_state(exchange_id)
        if state is None:
            return base
        return base + timedelta(milliseconds=state.offset_ms)

    async def sync_with_client(
        self,
        exchange_id: str,
        client: ServerTimeClientProtocol,
    ) -> ClockOffsetState:
        """Measure exchange server time offset directly using an async CCXT client."""
        before_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
        server_ms = int(await client.fetch_time())
        after_dt = datetime.now(tz=UTC)
        after_ms = int(after_dt.timestamp() * 1000)
        return self.update_from_exchange_time(
            exchange_id,
            exchange_server_time_ms=server_ms,
            local_before_ms=before_ms,
            local_after_ms=after_ms,
            synced_at_utc=after_dt,
        )


def diagnose_exchange_error(exchange_id: str, error_message: str) -> UserFriendlyErrorHint:
    """Translate raw exchange API errors into clear actionable guidance without leaking secrets."""
    msg = error_message.lower()
    venue = exchange_id.strip().lower()

    if "-4120" in msg or "algo order" in msg:
        return UserFriendlyErrorHint(
            error_code="ALGO_ORDER_ENDPOINT_REQUIRED",
            title="Stop-Loss memerlukan Algo Order API",
            action_hint=(
                f"Perbarui paket ccxt agar order STOP_MARKET di {venue} diarahkan ke "
                "endpoint Algo Order (/fapi/v1/algoOrder)."
            ),
            retryable=False,
        )
    if (
        "-2015" in msg
        or "10005" in msg
        or "permission denied" in msg
        or ("ip" in msg and ("whitelist" in msg or "invalid" in msg or "restrict" in msg))
    ):
        return UserFriendlyErrorHint(
            error_code="IP_OR_PERMISSION_DENIED",
            title="IP Whitelist atau izin API tidak cocok",
            action_hint=(
                f"IP publik laptop Anda kemungkinan berubah. Periksa IPv4 saat ini lalu "
                f"perbarui IP Whitelist & pastikan izin Futures aktif di {venue}."
            ),
            retryable=False,
        )
    if (
        "-1021" in msg
        or "10002" in msg
        or "timestamp" in msg
        or "recvwindow" in msg
        or "recv_window" in msg
    ):
        return UserFriendlyErrorHint(
            error_code="CLOCK_SKEW",
            title="Jam laptop tidak sinkron dengan server bursa",
            action_hint=(
                "Aktifkan sinkronisasi waktu otomatis (Set time automatically) di Windows/macOS, "
                "atau jalankan ulang Clock Offset Sync."
            ),
            retryable=True,
        )
    if "-1022" in msg or "10004" in msg or "signature" in msg or "error sign" in msg:
        return UserFriendlyErrorHint(
            error_code="SIGNATURE_MISMATCH",
            title="Signature API tidak valid",
            action_hint=(
                f"Pastikan API Secret dan skema kunci di {venue} disalin utuh tanpa spasi/baris "
                "ekstra, serta passphrase sesuai (jika wajib)."
            ),
            retryable=False,
        )
    if "reduceonly" in msg or "position side" in msg or "hedge" in msg:
        return UserFriendlyErrorHint(
            error_code="POSITION_MODE_MISMATCH",
            title="Mode posisi akun harus One-Way Mode",
            action_hint=(
                f"Tutup posisi yang ada lalu ubah Position Mode di {venue} dari Hedge Mode "
                "ke One-Way Mode."
            ),
            retryable=False,
        )
    if "post only" in msg or "post-only" in msg or "-5022" in msg:
        return UserFriendlyErrorHint(
            error_code="POST_ONLY_REJECTED",
            title="Order maker ditolak karena menyentuh spread",
            action_hint="Harga berubah cepat sebelum order masuk. Sistem aman dan tidak membayar taker.",
            retryable=True,
        )
    if "429" in msg or "rate limit" in msg or "ddos" in msg:
        return UserFriendlyErrorHint(
            error_code="RATE_LIMITED",
            title="Batas permintaan API tercapai sementara",
            action_hint="Sistem otomatis memberi jeda backoff. Kurangi jumlah simbol atau naikkan interval.",
            retryable=True,
        )
    if "insufficient" in msg or "margin" in msg:
        return UserFriendlyErrorHint(
            error_code="INSUFFICIENT_MARGIN",
            title="Margin USDT tidak mencukupi",
            action_hint="Periksa saldo dompet Futures Anda atau kecilkan max risk / equity sesi.",
            retryable=False,
        )
    if (
        "expired" in msg
        or "10003" in msg
        or "50113" in msg
        or ("api key" in msg and "invalid" in msg)
        or ("api-key" in msg and "invalid" in msg)
    ):
        return UserFriendlyErrorHint(
            error_code="API_KEY_INVALID_OR_EXPIRED",
            title="API key tidak valid atau sudah kedaluwarsa",
            action_hint=(
                f"Periksa status API key di {venue} (OKX menghapus key tanpa IP setelah 14 hari "
                "inaktif; Bybit setelah 90 hari)."
            ),
            retryable=False,
        )
    if (
        "timeout" in msg
        or "timed out" in msg
        or "cannot connect" in msg
        or "ssl" in msg
        or "dns" in msg
        or "name resolution" in msg
    ):
        return UserFriendlyErrorHint(
            error_code="NETWORK_OR_ISP_BLOCKED",
            title=f"Koneksi ke server {venue} terputus atau diblokir",
            action_hint=(
                "Periksa internet atau kemungkinan pemblokiran DNS/ISP lokal terhadap domain "
                "bursa (pertimbangkan DoH/VPN atau jaringan lain)."
            ),
            retryable=True,
        )
    return UserFriendlyErrorHint(
        error_code="EXCHANGE_ERROR",
        title=f"Kendala koneksi / respons pada {venue}",
        action_hint="Periksa koneksi internet Anda lalu coba ulang. Detail teknis ada di log audit.",
        retryable=True,
    )