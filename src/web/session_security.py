import hmac
import secrets
from urllib.parse import urlparse

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _extract_hostname(host_header: str) -> str | None:
    cleaned = host_header.strip().lower()
    if not cleaned:
        return None
    # Handle bracketed IPv6 like "[::1]:8765"
    if cleaned.startswith("["):
        end_idx = cleaned.find("]")
        if end_idx == -1:
            return None
        return cleaned[1:end_idx]
    if ":" in cleaned:
        return cleaned.split(":", maxsplit=1)[0]
    return cleaned


def is_allowed_local_host(host_header: str | None) -> bool:
    """Block DNS-rebinding requests by allowing only loopback Host headers."""
    if host_header is None:
        return False
    hostname = _extract_hostname(host_header)
    return hostname is not None and hostname in _ALLOWED_LOCAL_HOSTS


def build_security_headers() -> dict[str, str]:
    """Return strict response headers protecting the Local Web UI against XSS/framing."""
    return {
        "Content-Security-Policy": (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


class LocalSessionGuard:
    """Per-startup session & CSRF token guard protecting http://127.0.0.1 from drive-by sites."""

    def __init__(
        self,
        *,
        session_token: str | None = None,
        csrf_token: str | None = None,
    ) -> None:
        self._session_token = session_token or secrets.token_urlsafe(32)
        self._csrf_token = csrf_token or secrets.token_urlsafe(32)

    @property
    def session_token(self) -> str:
        return self._session_token

    @property
    def csrf_token(self) -> str:
        return self._csrf_token

    def verify_session_token(self, candidate: str | None) -> bool:
        if candidate is None or not candidate.strip():
            return False
        return hmac.compare_digest(candidate.strip(), self._session_token)

    def verify_csrf_token(self, candidate: str | None) -> bool:
        if candidate is None or not candidate.strip():
            return False
        return hmac.compare_digest(candidate.strip(), self._csrf_token)

    def is_same_origin(self, origin_header: str | None) -> bool:
        """Allow empty Origin (same-tab navigation) or strictly loopback HTTP/HTTPS origins."""
        if origin_header is None or not origin_header.strip():
            return True
        parsed = urlparse(origin_header.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        return hostname in _ALLOWED_LOCAL_HOSTS