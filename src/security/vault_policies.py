import ipaddress
from datetime import datetime

from src.security.vault_models import (
    ExchangeApiPermissionSnapshot,
    ForbiddenPermissionError,
    InsufficientPermissionError,
    IPWhitelistError,
    PolicyStaleError,
    ensure_utc,
    utc_now,
)


def parse_ip_or_network(raw_entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """Parse an IP/CIDR entry and strictly forbid 0.0.0.0/0 or ::/0 wildcards."""
    cleaned = raw_entry.strip()
    if not cleaned:
        raise IPWhitelistError("Empty IP address entry in whitelist.")
    try:
        network = ipaddress.ip_network(cleaned, strict=False)
    except ValueError as exc:
        raise IPWhitelistError(f"Invalid IP or CIDR entry in whitelist: {raw_entry!r}.") from exc
    if network.prefixlen == 0:
        raise IPWhitelistError(
            f"Wildcard IP whitelist '{raw_entry}' (0.0.0.0/0 or ::/0) is strictly prohibited."
        )
    return network


def validate_api_key_policy(
    snapshot: ExchangeApiPermissionSnapshot,
    *,
    required_egress_ips: frozenset[str] = frozenset(),
    max_verification_age_seconds: int = 3_600,
    now_utc: datetime | None = None,
) -> tuple[str, ...]:
    """Enforce zero-withdraw, no-transfer, futures-trade scope, and static IP whitelisting."""
    utc_now_dt = ensure_utc(now_utc or utc_now(), "now_utc")
    age_seconds = (utc_now_dt - snapshot.verified_at).total_seconds()
    if age_seconds > max_verification_age_seconds:
        raise PolicyStaleError(
            f"API permission verification is stale ({int(age_seconds)}s > "
            f"{max_verification_age_seconds}s) for exchange '{snapshot.exchange_id}'."
        )
    if age_seconds < -60:
        raise PolicyStaleError(
            f"API permission verification timestamp is in the future for '{snapshot.exchange_id}'."
        )

    if snapshot.can_withdraw:
        raise ForbiddenPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: withdrawal permission is ENABLED."
        )
    if snapshot.can_internal_transfer:
        raise ForbiddenPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: "
            "internal transfer permission is ENABLED."
        )
    if not snapshot.can_read:
        raise InsufficientPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: read permission is required."
        )
    if not snapshot.can_trade_futures:
        raise InsufficientPermissionError(
            f"API key for '{snapshot.exchange_id}' rejected: futures trade permission is required."
        )
    if not snapshot.ip_restricted or not snapshot.whitelisted_ips:
        raise IPWhitelistError(
            f"API key for '{snapshot.exchange_id}' rejected: "
            "exchange-side IP whitelisting is mandatory."
        )

    parsed_networks = [parse_ip_or_network(entry) for entry in snapshot.whitelisted_ips]
    normalized_entries = tuple(sorted({str(net) for net in parsed_networks}))

    for egress_raw in sorted(required_egress_ips):
        try:
            egress_ip = ipaddress.ip_address(egress_raw.strip())
        except ValueError as exc:
            raise IPWhitelistError(f"Invalid required egress IP: {egress_raw!r}.") from exc
        if not any(egress_ip in net for net in parsed_networks):
            raise IPWhitelistError(
                f"Execution server egress IP '{egress_ip}' is NOT covered by exchange whitelist "
                f"for '{snapshot.exchange_id}'."
            )

    return normalized_entries
