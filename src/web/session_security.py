import hmac
import secrets
from urllib.parse import urlparse

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _extract_hostname(host_header: str) -> str | None:
    cleaned = host_header.strip().lower()
    if not cleaned:
        return None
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


def build_security_headers(*, script_nonce: str | None = None) -> dict[str, str]:
    """Return strict response headers protecting the Local Web UI against XSS/framing."""
    script_src = "'self'" if not script_nonce else f"'self' 'nonce-{script_nonce}'"
    return {
        "Content-Security-Policy": (
            "default-src 'self'; "
            f"script-src {script_src}; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    }


def _is_loopback_url(raw_url: str, *, host_header: str | None = None) -> bool:
    parsed = urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname in _ALLOWED_LOCAL_HOSTS:
        return True
    if host_header is not None:
        expected = _extract_hostname(host_header)
        return expected is not None and hostname == expected and expected in _ALLOWED_LOCAL_HOSTS
    return False


class LocalSessionGuard:
    """Per-startup session, CSRF & nonce guard protecting http://127.0.0.1."""

    def __init__(
        self,
        *,
        session_token: str | None = None,
        csrf_token: str | None = None,
        csp_nonce: str | None = None,
    ) -> None:
        self._session_token = session_token or secrets.token_urlsafe(32)
        self._csrf_token = csrf_token or secrets.token_urlsafe(32)
        self._csp_nonce = csp_nonce or secrets.token_urlsafe(16)

    @property
    def session_token(self) -> str:
        return self._session_token

    @property
    def csrf_token(self) -> str:
        return self._csrf_token

    @property
    def csp_nonce(self) -> str:
        return self._csp_nonce

    def verify_session_token(self, candidate: str | None) -> bool:
        if candidate is None or not candidate.strip():
            return False
        return hmac.compare_digest(candidate.strip(), self._session_token)

    def verify_csrf_token(self, candidate: str | None) -> bool:
        if candidate is None or not candidate.strip():
            return False
        return hmac.compare_digest(candidate.strip(), self._csrf_token)

    def is_same_origin(
        self,
        origin_header: str | None,
        *,
        host_header: str | None = None,
        referer_header: str | None = None,
    ) -> bool:
        """Validate Origin (handling browser 'Origin: null' via Referer/Host fallback)."""
        cleaned = "" if origin_header is None else origin_header.strip()
        if not cleaned or cleaned.lower() == "null":
            if referer_header is not None and referer_header.strip():
                return _is_loopback_url(referer_header, host_header=host_header)
            return True
        return _is_loopback_url(cleaned, host_header=host_header)