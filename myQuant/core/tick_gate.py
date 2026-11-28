from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple

from myQuant.utils.time_utils import ensure_tz_aware
from myQuant.utils.clock import market_timezone, to_market_time


def _freeze_tick_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {
                key: _freeze_tick_value(item)
                for key, item in value.items()
            }
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_tick_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(
            _freeze_tick_value(item) for item in value
        )
    return value


@dataclass(frozen=True)
class FeedHealthSnapshot:
    snapshot_sequence: int
    connection_generation: int
    consecutive_healthy_ticks: int
    required_healthy_ticks: int
    current_price_trusted: bool
    price_exit_allowed: bool
    entry_allowed: bool
    entry_reason: Optional[str]
    operator_critical: bool
    critical_reason: Optional[str]
    as_of: Optional[datetime]
    capital_trusted: bool = True
    capital_as_of: Optional[datetime] = None
    capital_reason: Optional[str] = None
    reconciliation_trusted: bool = True
    reconciliation_as_of: Optional[datetime] = None
    reconciliation_reason: Optional[str] = None
    strategy_ready: bool = True
    strategy_readiness_reasons: Tuple[str, ...] = ()
    contract_snapshot_trusted: bool = True
    contract_snapshot_as_of: Optional[datetime] = None
    contract_snapshot_reason: Optional[str] = None
    live_bid_reason: Optional[str] = None

    @property
    def entry_streak_ready(self) -> bool:
        """Return whether this snapshot satisfies its configured tick wall."""
        return (
            self.required_healthy_ticks > 0
            and self.consecutive_healthy_ticks >= self.required_healthy_ticks
        )


@dataclass(frozen=True)
class ClassifiedTick:
    source: str
    symbol: str
    price: Optional[float]
    volume: Optional[int]
    exchange_ts: Optional[datetime]
    ingest_ts: datetime
    broker_delta_sec: Optional[float]
    price_valid: bool
    timestamp_valid: bool
    volume_valid: bool
    clock_valid: bool
    identity_valid: bool
    connection_generation: int
    reasons: Tuple[str, ...]
    raw: Mapping[str, Any]

    def to_strategy_mapping(self) -> Dict[str, Any]:
        tick: Dict[str, Any] = {
            "source": self.source,
            "symbol": self.symbol,
            "timestamp": self.exchange_ts,
            "exchange_timestamp": self.exchange_ts,
            "ingest_ts": self.ingest_ts,
            "connection_generation": self.connection_generation,
            "price_valid": self.price_valid,
            "timestamp_valid": self.timestamp_valid,
            "volume_valid": self.volume_valid,
            "clock_valid": self.clock_valid,
            "identity_valid": self.identity_valid,
            "raw": dict(self.raw),
        }
        if self.price_valid and self.price is not None:
            tick["price"] = self.price
            tick["close"] = self.price
            tick["open"] = self.price
            tick["high"] = self.price
            tick["low"] = self.price
        if self.volume is not None:
            tick["volume"] = self.volume
        return tick


class TickClassifier:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self._config = config
        self._feed_health = config["feed_health"]
        self._last_good_price: Dict[str, float] = {}
        self._last_good_exchange_ts: Dict[str, datetime] = {}
        self._duplicate_exchange_timestamp_streak: Dict[str, int] = {}
        self._last_connection_generation: Dict[str, int] = {}
        self._max_duplicate_exchange_timestamp_streak = int(
            self._feed_health[
                "max_consecutive_duplicate_exchange_timestamps"
            ]
        )
        if self._max_duplicate_exchange_timestamp_streak < 1:
            raise ValueError(
                "max_consecutive_duplicate_exchange_timestamps must be positive"
            )

    def classify(
        self,
        raw_tick: Mapping[str, Any],
        *,
        connection_generation: int,
    ) -> ClassifiedTick:
        reasons: list[str] = []
        source = str(raw_tick.get("source", "") or "")
        symbol = str(raw_tick.get("symbol", "") or "")
        normalized_generation = int(connection_generation)
        prior_generation = self._last_connection_generation.get(symbol)
        if (
            prior_generation is not None
            and prior_generation != normalized_generation
        ):
            # A reconnect starts a new transport sequence. Do not carry an
            # old connection's timestamp or duplicate streak into it.
            self._last_good_exchange_ts.pop(symbol, None)
            self._duplicate_exchange_timestamp_streak[symbol] = 0
        self._last_connection_generation[symbol] = normalized_generation
        symbol_optional = source == "FILE"
        identity_valid = bool(source and (symbol or symbol_optional))
        if not source:
            reasons.append("SOURCE_MISSING")
        if not symbol and not symbol_optional:
            reasons.append("SYMBOL_MISSING")
        if source == "BROKER_STREAM":
            snapshot = self._config["instrument"]["contract_snapshot"]
            expected_symbol = str(snapshot["symbol"])
            expected_token = str(snapshot["token"])
            broker_token = str(raw_tick.get("instrument_token", "") or "")
            if not broker_token:
                identity_valid = False
                reasons.append("BROKER_TOKEN_MISSING")
            elif broker_token != expected_token:
                identity_valid = False
                reasons.append("BROKER_TOKEN_MISMATCH")
            if symbol != expected_symbol:
                identity_valid = False
                reasons.append("BROKER_SYMBOL_MISMATCH")
        ingest_ts = self._parse_timestamp(raw_tick.get("ingest_ts"))
        if ingest_ts is None:
            raise ValueError("raw_tick.ingest_ts is required")

        raw_price = raw_tick.get("raw_price")
        price = self._parse_price(raw_price, source)
        price_valid = True
        if price is None:
            price_valid = False
            reasons.append("PRICE_MISSING")
        elif not math.isfinite(price) or price <= 0.0:
            price_valid = False
            reasons.append("PRICE_INVALID")
        else:
            last_good_price = self._last_good_price.get(symbol)
            if last_good_price is not None:
                jump_fraction = abs(price - last_good_price) / last_good_price
                if jump_fraction > float(
                    self._feed_health["max_price_jump_fraction"]
                ):
                    price_valid = False
                    reasons.append("PRICE_JUMP")

        exchange_ts = self._parse_timestamp(
            raw_tick.get("exchange_timestamp", raw_tick.get("timestamp"))
        )
        timestamp_valid = exchange_ts is not None
        if not timestamp_valid:
            reasons.append("TIMESTAMP_MISSING")
        elif exchange_ts is not None:
            prior_ts = self._last_good_exchange_ts.get(symbol)
            # Broker quote feeds commonly publish several updates within the
            # same exchange-timestamp second. Equal timestamps are still
            # monotonic and can be fresh; only a backwards timestamp is bad.
            if prior_ts is None:
                self._duplicate_exchange_timestamp_streak[symbol] = 0
            elif exchange_ts < prior_ts:
                self._duplicate_exchange_timestamp_streak[symbol] = 0
                if bool(
                    self._feed_health["require_monotonic_exchange_timestamp"]
                ):
                    timestamp_valid = False
                    reasons.append("TIMESTAMP_NON_MONOTONIC")
            elif exchange_ts == prior_ts:
                duplicate_streak = (
                    self._duplicate_exchange_timestamp_streak.get(symbol, 0)
                    + 1
                )
                self._duplicate_exchange_timestamp_streak[symbol] = (
                    duplicate_streak
                )
                if duplicate_streak >= self._max_duplicate_exchange_timestamp_streak:
                    timestamp_valid = False
                    reasons.append("TIMESTAMP_DUPLICATE_STREAK")
            else:
                self._duplicate_exchange_timestamp_streak[symbol] = 0

        broker_delta_sec: Optional[float] = None
        clock_valid = False
        if exchange_ts is not None:
            broker_delta_sec = abs((ingest_ts - exchange_ts).total_seconds())
            clock_valid = (
                broker_delta_sec
                <= float(self._feed_health["max_clock_delta_sec"])
            )
            if not clock_valid:
                reasons.append("CLOCK_DELTA_INVALID")
        else:
            reasons.append("CLOCK_DELTA_UNKNOWN")

        volume = self._parse_volume(raw_tick.get("raw_volume"))
        volume_valid = volume is not None and volume >= 0
        if not volume_valid:
            reasons.append("VOLUME_INVALID")

        if price_valid and price is not None:
            self._last_good_price[symbol] = price
        if timestamp_valid and exchange_ts is not None:
            self._last_good_exchange_ts[symbol] = exchange_ts

        raw_audit = raw_tick.get("raw", raw_tick)
        if not isinstance(raw_audit, Mapping):
            raise TypeError("raw_tick.raw must be a mapping")
        return ClassifiedTick(
            source=source,
            symbol=symbol,
            price=price,
            volume=volume,
            exchange_ts=exchange_ts,
            ingest_ts=ingest_ts,
            broker_delta_sec=broker_delta_sec,
            price_valid=price_valid,
            timestamp_valid=timestamp_valid,
            volume_valid=volume_valid,
            clock_valid=clock_valid,
            identity_valid=identity_valid,
            connection_generation=normalized_generation,
            reasons=tuple(reasons),
            raw=_freeze_tick_value(raw_audit),
        )

    @staticmethod
    def _parse_volume(raw_volume: Any) -> Optional[int]:
        if raw_volume is None or raw_volume == "":
            return None
        try:
            return int(raw_volume)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_price(raw_price: Any, source: str) -> Optional[float]:
        if raw_price is None or raw_price == "":
            return None
        try:
            parsed = float(raw_price)
        except (TypeError, ValueError):
            return None
        if source == "BROKER_STREAM":
            return parsed / 100.0
        return parsed

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime]:
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return to_market_time(value)
        if isinstance(value, (int, float)):
            try:
                seconds = float(value)
                if seconds > 1_000_000_000_000:
                    seconds = seconds / 1000.0
                return datetime.fromtimestamp(seconds, tz=market_timezone())
            except (OverflowError, OSError, ValueError):
                return None
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            return ensure_tz_aware(
                parsed,
                default_tz=market_timezone(),
            )
        return to_market_time(parsed)
