import json
import secrets
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from enum import Enum
from typing import Protocol
from urllib.error import URLError

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from src.execution.circuit_breaker import CircuitBreaker
from src.security.vault import redact_secrets

ClockFn = Callable[[], datetime]
StatusProviderFn = Callable[[], str]


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class AlertSeverity(str, Enum):
    """Notification severity levels sent to the operator's phone."""

    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class TelegramBotConfig(BaseModel):
    """Configuration enforcing strict chat_id allowlist and alert cooldowns."""

    model_config = ConfigDict(frozen=True)

    bot_token: SecretStr
    allowed_chat_ids: frozenset[str] = Field(..., min_length=1)
    timeout_seconds: float = Field(default=5.0, gt=0.0, le=30.0)
    cooldown_seconds: int = Field(default=60, ge=0)
    confirm_ttl_seconds: int = Field(default=60, ge=10, le=300)
    extra_secrets_to_scrub: tuple[str, ...] = ()


class AlertDeliveryResult(BaseModel):
    """Secret-free result of attempting to deliver an alert to Telegram chats."""

    model_config = ConfigDict(frozen=True)

    sent_count: int = Field(..., ge=0)
    skipped_cooldown: bool
    errors: tuple[str, ...] = ()


class CommandReply(BaseModel):
    """Structured result emitted by TelegramCommandRouter."""

    model_config = ConfigDict(frozen=True)

    authorized: bool
    executed: bool
    replayed: bool = False
    reply_text: str


class TelegramTransportProtocol(Protocol):
    """HTTP JSON POST abstraction allowing deterministic offline unit tests."""

    def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float,
    ) -> dict[str, object]: ...


class UrllibTelegramTransport:
    """Zero-dependency stdlib HTTP POST transport for the Telegram Bot API."""

    def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float,
    ) -> dict[str, object]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise TypeError("Telegram API returned a non-object JSON payload.")
        return {str(k): v for k, v in parsed.items()}


class TelegramNotifier:
    """Sends secret-scrubbed, cooldown-protected alerts to allowlisted Telegram chats."""

    def __init__(
        self,
        config: TelegramBotConfig,
        *,
        transport: TelegramTransportProtocol | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._config = config
        self._transport: TelegramTransportProtocol = transport or UrllibTelegramTransport()
        self._clock: ClockFn = clock or _utc_now
        self._last_sent: dict[str, datetime] = {}

    def _scrub(self, text: str) -> str:
        secrets_list = (
            self._config.bot_token.get_secret_value(),
            *self._config.extra_secrets_to_scrub,
        )
        return redact_secrets(text, secrets_list)

    def send_alert(
        self,
        severity: AlertSeverity,
        title: str,
        body: str,
        *,
        dedup_key: str | None = None,
        bypass_cooldown: bool = False,
    ) -> AlertDeliveryResult:
        now_utc = _ensure_utc(self._clock(), "clock()")
        if dedup_key is not None and not bypass_cooldown and self._config.cooldown_seconds > 0:
            prev = self._last_sent.get(dedup_key)
            if prev is not None:
                elapsed = (now_utc - prev).total_seconds()
                if elapsed < float(self._config.cooldown_seconds):
                    return AlertDeliveryResult(sent_count=0, skipped_cooldown=True)

        safe_text = self._scrub(f"[{severity.value}] {title}\n{body}")
        token = self._config.bot_token.get_secret_value()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        sent = 0
        errors: list[str] = []

        for chat_id in sorted(self._config.allowed_chat_ids):
            try:
                resp = self._transport.post_json(
                    url,
                    {"chat_id": chat_id, "text": safe_text},
                    timeout_seconds=self._config.timeout_seconds,
                )
                if resp.get("ok") is True:
                    sent += 1
                else:
                    desc = str(resp.get("description") or "unknown error")
                    errors.append(self._scrub(f"chat={chat_id}: {desc}"))
            except (
                URLError,
                TimeoutError,
                OSError,
                TypeError,
                ValueError,
                json.JSONDecodeError,
            ) as exc:
                errors.append(self._scrub(f"chat={chat_id}: {type(exc).__name__}: {exc}"))

        if dedup_key is not None and sent > 0:
            self._last_sent[dedup_key] = now_utc

        return AlertDeliveryResult(
            sent_count=sent,
            skipped_cooldown=False,
            errors=tuple(errors),
        )

    def notify_battery_low(self, percent: int) -> AlertDeliveryResult:
        return self.send_alert(
            AlertSeverity.CRITICAL,
            "Baterai Laptop Kritis",
            f"Sisa baterai {percent}% (tidak mengisi). Sistem menjeda entry baru.",
            dedup_key="laptop:battery_low",
            bypass_cooldown=True,
        )

    def notify_ip_changed(self, new_ip: str) -> AlertDeliveryResult:
        return self.send_alert(
            AlertSeverity.WARNING,
            "IP Publik Laptop Berubah",
            f"IPv4 baru: {new_ip}. Perbarui IP Whitelist API bursa Anda.",
            dedup_key=f"laptop:ip:{new_ip}",
        )

    def notify_key_expiry(self, exchange_id: str, days_remaining: int) -> AlertDeliveryResult:
        return self.send_alert(
            AlertSeverity.WARNING,
            f"API Key {exchange_id} Segera Kedaluwarsa",
            f"Sisa ~{days_remaining} hari sebelum batas inaktivitas tanpa IP whitelist.",
            dedup_key=f"key:expiry:{exchange_id}",
        )


class TelegramCommandRouter:
    """Authorizes and executes safe remote commands (/status, /pause, 2-step /kill)."""

    def __init__(
        self,
        config: TelegramBotConfig,
        *,
        circuit_breaker: CircuitBreaker,
        status_provider: StatusProviderFn | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        self._config = config
        self._breaker = circuit_breaker
        self._status_provider: StatusProviderFn = status_provider or self._default_status
        self._clock: ClockFn = clock or _utc_now
        self._seen_update_ids: set[int] = set()
        self._pending_kill_codes: dict[str, tuple[str, datetime]] = {}

    def _default_status(self) -> str:
        allowed, reason = self._breaker.is_entry_allowed("__telegram_probe__")
        return "NORMAL (entries allowed)" if allowed else f"PAUSED ({reason})"

    def handle_command(
        self,
        *,
        update_id: int,
        chat_id: str,
        text: str,
    ) -> CommandReply:
        if update_id in self._seen_update_ids:
            return CommandReply(
                authorized=False,
                executed=False,
                replayed=True,
                reply_text="Duplicate update ignored.",
            )
        if chat_id not in self._config.allowed_chat_ids:
            return CommandReply(
                authorized=False,
                executed=False,
                reply_text="Unauthorized chat_id.",
            )

        self._seen_update_ids.add(update_id)
        parts = text.strip().split()
        if not parts:
            return CommandReply(authorized=True, executed=False, reply_text="Empty command.")

        cmd = parts[0].lower()
        now_utc = _ensure_utc(self._clock(), "clock()")

        if cmd == "/status":
            return CommandReply(
                authorized=True,
                executed=True,
                reply_text=f"Status: {self._status_provider()}",
            )

        if cmd == "/pause":
            self._breaker.trip_global(f"Paused via Telegram (chat={chat_id})")
            return CommandReply(
                authorized=True,
                executed=True,
                reply_text="Entry baru dijeda. Order reduceOnly SL/TP tetap aktif di bursa.",
            )

        if cmd == "/reset":
            return CommandReply(
                authorized=True,
                executed=False,
                reply_text="Reset kill-switch dilarang via Telegram. Lakukan di laptop/console.",
            )

        if cmd == "/kill":
            if len(parts) == 1:
                code = secrets.token_hex(3).upper()
                self._pending_kill_codes[chat_id] = (code, now_utc)
                return CommandReply(
                    authorized=True,
                    executed=False,
                    reply_text=(
                        f"Konfirmasi Kill-Switch: balas '/kill {code}' dalam "
                        f"{self._config.confirm_ttl_seconds} detik."
                    ),
                )

            provided = parts[1].upper()
            pending = self._pending_kill_codes.get(chat_id)
            if pending is None:
                return CommandReply(
                    authorized=True,
                    executed=False,
                    reply_text="Belum ada permintaan /kill aktif. Kirim '/kill' terlebih dahulu.",
                )
            expected_code, created_at = pending
            age_s = (now_utc - created_at).total_seconds()
            if age_s > float(self._config.confirm_ttl_seconds):
                self._pending_kill_codes.pop(chat_id, None)
                return CommandReply(
                    authorized=True,
                    executed=False,
                    reply_text="Kode konfirmasi kedaluwarsa. Kirim '/kill' ulang.",
                )
            if provided != expected_code:
                return CommandReply(
                    authorized=True,
                    executed=False,
                    reply_text="Kode konfirmasi tidak cocok. Kill-Switch dibatalkan.",
                )

            self._pending_kill_codes.pop(chat_id, None)
            self._breaker.trip_global(f"Emergency kill via Telegram (chat={chat_id})")
            return CommandReply(
                authorized=True,
                executed=True,
                reply_text="KILL-SWITCH GLOBAL AKTIF. Seluruh entry baru diblokir.",
            )

        return CommandReply(
            authorized=True,
            executed=False,
            reply_text="Perintah tidak dikenal. Tersedia: /status, /pause, /kill.",
        )