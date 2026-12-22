import json
import logging
import sys
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import TextIO

from src.security.vault import SecretScrubbingFilter, redact_secrets

_CORRELATION_ID_CTX: ContextVar[str | None] = ContextVar("dtc_correlation_id", default=None)

_RESERVED_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def get_correlation_id() -> str | None:
    """Return the active async/thread correlation ID, if bound."""
    return _CORRELATION_ID_CTX.get()


def set_correlation_id(correlation_id: str | None) -> Token[str | None]:
    """Bind a correlation/request ID for downstream structured logs."""
    return _CORRELATION_ID_CTX.set(correlation_id)


def reset_correlation_id(token: Token[str | None]) -> None:
    """Restore previous correlation ID after request/task completion."""
    _CORRELATION_ID_CTX.reset(token)


class StructuredJsonFormatter(logging.Formatter):
    """Single-line UTC JSON log formatter with correlation ID and optional secret scrubbing."""

    def __init__(self, *, secrets_to_scrub: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets_to_scrub = tuple(s for s in secrets_to_scrub if s and len(s) >= 4)

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat()
        message = record.getMessage()
        if self._secrets_to_scrub:
            message = redact_secrets(message, self._secrets_to_scrub)

        payload: dict[str, object] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "correlation_id": get_correlation_id(),
        }

        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_ATTRS or key.startswith("_"):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                safe_val: object = (
                    redact_secrets(value, self._secrets_to_scrub)
                    if isinstance(value, str) and self._secrets_to_scrub
                    else value
                )
                payload[key] = safe_val
            else:
                text_val = str(value)
                payload[key] = (
                    redact_secrets(text_val, self._secrets_to_scrub)
                    if self._secrets_to_scrub
                    else text_val
                )

        if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            exc_text = self.formatException(record.exc_info)
            payload["exception"] = (
                redact_secrets(exc_text, self._secrets_to_scrub)
                if self._secrets_to_scrub
                else exc_text
            )

        return json.dumps(payload, separators=(",", ":"), default=str)


def configure_structured_logging(
    *,
    logger_name: str = "dandelion_trade_core",
    level: int = logging.INFO,
    secret_filter: SecretScrubbingFilter | None = None,
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure a JSON-emitting logger without duplicating handlers."""
    target_logger = logging.getLogger(logger_name)
    target_logger.setLevel(level)
    target_logger.propagate = False

    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setLevel(level)
    handler.setFormatter(StructuredJsonFormatter())
    if secret_filter is not None:
        handler.addFilter(secret_filter)

    target_logger.handlers.clear()
    target_logger.addHandler(handler)
    return target_logger
