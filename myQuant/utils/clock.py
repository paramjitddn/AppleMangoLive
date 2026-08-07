"""Strict wall-clock single source of truth.

The market timezone is validated and bound once from the frozen configuration.
Only ``_instant`` reads the operating-system clock. All other code receives
explicit aware values or calls the single runtime primitive ``now()``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytz


IST = pytz.timezone("Asia/Kolkata")  # compatibility constant; not the SSOT
_MARKET_TZ = None
_MARKET_TZ_NAME = None


def _instant() -> datetime:
    """Read the OS clock once and return an aware UTC instant."""
    return datetime.now(timezone.utc)


def configure_market_timezone(name: str):
    """Validate and bind the market timezone exactly once.

    Re-validating the same timezone is idempotent so GUI/config validation can
    run more than once. Changing it after the first successful bind is a
    process-level configuration error.
    """
    global _MARKET_TZ, _MARKET_TZ_NAME
    if not isinstance(name, str) or not name.strip():
        raise ValueError("session.timezone must be a non-empty timezone name")
    requested = name.strip()
    if _MARKET_TZ is not None:
        if requested != _MARKET_TZ_NAME:
            raise RuntimeError(
                "Market timezone is already bound to "
                f"{_MARKET_TZ_NAME!r}; refusing to change it to {requested!r}"
            )
        return _MARKET_TZ
    try:
        tz = pytz.timezone(requested)
    except pytz.UnknownTimeZoneError as exc:
        raise ValueError(f"Invalid session.timezone: {name!r}") from exc
    canonical = getattr(tz, "zone", name.strip())
    _MARKET_TZ = tz
    _MARKET_TZ_NAME = canonical
    return tz


def market_timezone():
    """Return the validated, process-wide market timezone."""
    if _MARKET_TZ is None:
        raise RuntimeError(
            "Clock SSOT is not configured; validate and freeze config first"
        )
    return _MARKET_TZ


def market_timezone_name() -> str:
    """Return the canonical name of the bound market timezone."""
    market_timezone()
    assert _MARKET_TZ_NAME is not None
    return _MARKET_TZ_NAME


def now() -> datetime:
    """Return one aware instant represented in the bound market timezone."""
    return _instant().astimezone(market_timezone())


def utc_now() -> datetime:
    """Compatibility view of the one canonical runtime instant."""
    return now().astimezone(timezone.utc)


def now_ist() -> datetime:
    """Compatibility alias for the canonical market-time ``now()``."""
    return now()


def to_market_time(at: datetime) -> datetime:
    """Normalize one explicitly supplied aware instant to market time."""
    if not isinstance(at, datetime):
        raise TypeError("to_market_time(at) requires a datetime argument")
    if at.tzinfo is None:
        raise ValueError("to_market_time(at) requires a timezone-aware datetime")
    return at.astimezone(market_timezone())


def trading_date(at: datetime) -> date:
    """Return the market trading date for an explicitly supplied instant."""
    if not isinstance(at, datetime):
        raise TypeError("trading_date(at) requires a datetime argument")
    return to_market_time(at).date()
