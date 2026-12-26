from datetime import UTC, datetime, timedelta
from urllib.error import URLError

from pydantic import SecretStr

from src.execution.circuit_breaker import CircuitBreaker
from src.notifications import (
    AlertSeverity,
    TelegramBotConfig,
    TelegramCommandRouter,
    TelegramNotifier,
)

_TOKEN = "123456:TOP_SECRET_BOT_TOKEN_XYZ"
_CHAT_OK = "99887766"
_NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)


class _FakeTransport:
    def __init__(self, *, fail_error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self._fail_error = fail_error

    def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        timeout_seconds: float,
    ) -> dict[str, object]:
        self.calls.append((url, payload))
        if self._fail_error is not None:
            raise self._fail_error
        return {"ok": True}


def _config() -> TelegramBotConfig:
    return TelegramBotConfig(
        bot_token=SecretStr(_TOKEN),
        allowed_chat_ids=frozenset({_CHAT_OK}),
        cooldown_seconds=60,
        confirm_ttl_seconds=60,
        extra_secrets_to_scrub=("API_SECRET_999999",),
    )


def test_notifier_cooldown_critical_bypass_and_secret_scrubbing() -> None:
    now = [_NOW]
    transport = _FakeTransport()
    notifier = TelegramNotifier(_config(), transport=transport, clock=lambda: now[0])

    first = notifier.send_alert(
        AlertSeverity.WARNING,
        "Slippage Spike",
        "Key=API_SECRET_999999",
        dedup_key="slip:btc",
    )
    assert first.sent_count == 1
    assert first.skipped_cooldown is False
    sent_text = str(transport.calls[0][1]["text"])
    assert "API_SECRET_999999" not in sent_text
    assert "[REDACTED]" in sent_text

    # Second alert inside cooldown window is suppressed
    suppressed = notifier.send_alert(
        AlertSeverity.WARNING,
        "Slippage Spike",
        "repeat",
        dedup_key="slip:btc",
    )
    assert suppressed.skipped_cooldown is True
    assert len(transport.calls) == 1

    # CRITICAL bypasses cooldown
    crit = notifier.notify_battery_low(12)
    assert crit.sent_count == 1
    assert len(transport.calls) == 2

    # After cooldown expires, alert sends again
    now[0] = now[0] + timedelta(seconds=61)
    after = notifier.notify_ip_changed("203.0.113.50")
    assert after.sent_count == 1

    # Transport error containing bot token is scrubbed before returning
    failing = TelegramNotifier(
        _config(),
        transport=_FakeTransport(fail_error=URLError(f"bad url {_TOKEN}")),
        clock=lambda: now[0],
    )
    err_res = failing.notify_key_expiry("okx", 3)
    assert err_res.sent_count == 0
    assert _TOKEN not in err_res.errors[0]
    assert "[REDACTED]" in err_res.errors[0]


def test_command_router_auth_replay_reset_block_and_2step_kill() -> None:
    now = [_NOW]
    breaker = CircuitBreaker(clock=lambda: now[0])
    router = TelegramCommandRouter(
        _config(),
        circuit_breaker=breaker,
        clock=lambda: now[0],
    )

    # Unauthorized chat rejected
    unauth = router.handle_command(update_id=1, chat_id="111", text="/pause")
    assert unauth.authorized is False
    assert breaker.is_entry_allowed("acc_1")[0] is True

    # Status works
    st = router.handle_command(update_id=2, chat_id=_CHAT_OK, text="/status")
    assert st.executed is True
    assert "NORMAL" in st.reply_text

    # Replay update_id rejected
    rep = router.handle_command(update_id=2, chat_id=_CHAT_OK, text="/pause")
    assert rep.replayed is True
    assert breaker.is_entry_allowed("acc_1")[0] is True

    # /reset forbidden over Telegram
    rst = router.handle_command(update_id=3, chat_id=_CHAT_OK, text="/reset")
    assert rst.executed is False

    # 2-step /kill: wrong code rejected, valid code trips global breaker
    step1 = router.handle_command(update_id=4, chat_id=_CHAT_OK, text="/kill")
    assert step1.executed is False
    code = step1.reply_text.split("'/kill ")[1].split("'")[0]

    wrong = router.handle_command(update_id=5, chat_id=_CHAT_OK, text="/kill BAD000")
    assert wrong.executed is False
    assert breaker.is_entry_allowed("acc_1")[0] is True

    ok = router.handle_command(update_id=6, chat_id=_CHAT_OK, text=f"/kill {code}")
    assert ok.executed is True
    assert breaker.is_entry_allowed("acc_1")[0] is False

    # Expired code rejected
    breaker.reset_global()
    step_exp = router.handle_command(update_id=7, chat_id=_CHAT_OK, text="/kill")
    code_exp = step_exp.reply_text.split("'/kill ")[1].split("'")[0]
    now[0] = now[0] + timedelta(seconds=65)
    late = router.handle_command(update_id=8, chat_id=_CHAT_OK, text=f"/kill {code_exp}")
    assert late.executed is False
    assert breaker.is_entry_allowed("acc_1")[0] is True