from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import math
from typing import Any, Mapping, Optional

from myQuant.core.tick_gate import ClassifiedTick, FeedHealthSnapshot
from myQuant.utils.clock import trading_date


class FeedHealthMonitor:
    def __init__(self, config: Mapping[str, Any]) -> None:
        self._feed_health = config["feed_health"]
        self._use_vwap = bool(config["strategy"]["use_vwap"])
        self._live_profile = config["run_profile"] == "STREAM_LIVE"
        self._stream_profile = config["data_source"]["kind"] == "BROKER_STREAM"
        self._contract_snapshot_trusted = not self._stream_profile
        self._contract_snapshot_as_of: Optional[datetime] = None
        self._contract_snapshot_reason: Optional[str] = (
            None
            if not self._stream_profile
            else "CONTRACT_SNAPSHOT_NOT_OBSERVED"
        )
        self._required_healthy_ticks = int(
            self._feed_health["min_consecutive_healthy_ticks_before_entry"]
        )
        self._connection_generation = 0
        self._connection_subscribed = False
        self._consecutive_healthy_ticks = 0
        self._last_symbol: Optional[str] = None
        self._last_session_date: Optional[date] = None
        self._last_trusted_tick: Optional[ClassifiedTick] = None
        self._untrusted_since: Optional[datetime] = None
        self._capital_trusted = not self._live_profile
        self._capital_as_of: Optional[datetime] = None
        self._capital_reason: Optional[str] = (
            "MARGIN_NEVER_OBSERVED" if self._live_profile else None
        )
        self._reconciliation_trusted = not self._live_profile
        self._reconciliation_as_of: Optional[datetime] = None
        self._reconciliation_reason: Optional[str] = (
            "BROKER_RECONCILIATION_NEVER_OBSERVED"
            if self._live_profile
            else None
        )
        self._strategy_ready = False
        self._strategy_readiness_reasons: tuple[str, ...] = (
            "STRATEGY_READINESS_NOT_OBSERVED",
        )
        self._snapshot_sequence = 0
        self._live_bid_reason: Optional[str] = None
        self._snapshot = self._make_snapshot(
            current_price_trusted=False,
            price_exit_allowed=False,
            entry_allowed=False,
            entry_reason="FEED_DISCONNECTED",
            operator_critical=False,
            critical_reason=None,
            as_of=None,
        )

    @property
    def connection_generation(self) -> int:
        return self._connection_generation

    def get_snapshot(self) -> FeedHealthSnapshot:
        return self._snapshot

    def record_live_bid_status(self, reason: str) -> None:
        """Publish depth health alongside existing LTP and account health."""
        if reason != self._live_bid_reason:
            self._live_bid_reason = reason
            self._snapshot = replace(self._snapshot, live_bid_reason=reason)

    def record_capital_observation(
        self,
        *,
        as_of: datetime,
        available_capital: Optional[float],
        error: Optional[str] = None,
    ) -> FeedHealthSnapshot:
        """Record broker Available Capital in the entry-health SSOT."""
        self._require_aware(as_of, "capital observation")
        if not self._live_profile:
            return self._snapshot
        valid = False
        if error is None and available_capital is not None:
            try:
                parsed = float(available_capital)
                valid = math.isfinite(parsed) and parsed > 0.0
            except (TypeError, ValueError):
                valid = False
        self._capital_trusted = valid
        self._capital_as_of = as_of
        self._capital_reason = (
            None
            if valid
            else (str(error).strip() if error else "MARGIN_INVALID")
        )
        return self._rebuild_snapshot(as_of)

    def record_reconciliation_observation(
        self,
        *,
        as_of: datetime,
        matched: bool,
        reason: Optional[str] = None,
    ) -> FeedHealthSnapshot:
        """Record broker/local position and order reconciliation health."""
        self._require_aware(as_of, "reconciliation observation")
        if not self._live_profile:
            return self._snapshot
        self._reconciliation_trusted = bool(matched)
        self._reconciliation_as_of = as_of
        self._reconciliation_reason = (
            None
            if matched
            else (str(reason).strip() if reason else "BROKER_RECONCILIATION_MISMATCH")
        )
        return self._rebuild_snapshot(as_of)

    def record_strategy_readiness(
        self,
        *,
        as_of: datetime,
        ready: bool,
        reasons: tuple[str, ...],
    ) -> FeedHealthSnapshot:
        """Record all enabled strategy warm-up readiness in the health SSOT."""
        self._require_aware(as_of, "strategy readiness observation")
        normalized_reasons = tuple(
            str(reason).strip()
            for reason in reasons
            if str(reason).strip()
        )
        if ready and normalized_reasons:
            raise ValueError("Ready strategy observation cannot contain reasons")
        if not ready and not normalized_reasons:
            raise ValueError("Unready strategy observation requires reasons")
        self._strategy_ready = bool(ready)
        self._strategy_readiness_reasons = normalized_reasons
        return self._rebuild_snapshot(as_of)

    def record_contract_snapshot_observation(
        self,
        *,
        as_of: datetime,
        trusted: bool,
        reason: Optional[str] = None,
    ) -> FeedHealthSnapshot:
        if not isinstance(as_of, datetime) or as_of.tzinfo is None:
            raise ValueError(
                "Contract snapshot observation time must be timezone-aware"
            )
        self._contract_snapshot_trusted = bool(trusted)
        self._contract_snapshot_as_of = as_of
        self._contract_snapshot_reason = (
            None
            if trusted
            else (
                str(reason).strip()
                if reason
                else "CONTRACT_SNAPSHOT_UNTRUSTED"
            )
        )
        return self._rebuild_snapshot(as_of)

    def record_connection_event(
        self,
        *,
        status: str,
        connection_generation: int,
        as_of: datetime,
    ) -> FeedHealthSnapshot:
        if not isinstance(as_of, datetime) or as_of.tzinfo is None:
            raise ValueError(
                "Connection health event time must be timezone-aware"
            )
        normalized_status = str(status).strip().upper()
        if normalized_status not in {
            "SUBSCRIBED",
            "DISCONNECTED",
            "RECONNECTING",
            "FAILED",
            "FROZEN",
        }:
            raise ValueError(f"Unknown connection health event: {status!r}")

        generation = int(connection_generation)
        if generation < 0:
            raise ValueError(
                "Connection generation must be non-negative"
            )
        if normalized_status == "SUBSCRIBED" and generation == 0:
            raise ValueError(
                "SUBSCRIBED requires a positive connection generation"
            )
        if generation < self._connection_generation:
            raise ValueError(
                "Connection generation moved backwards: "
                f"{generation} < {self._connection_generation}"
            )

        generation_changed = generation != self._connection_generation
        was_subscribed = self._connection_subscribed
        self._connection_generation = generation
        self._connection_subscribed = normalized_status == "SUBSCRIBED"

        if (
            generation_changed
            or not self._connection_subscribed
            or not was_subscribed
        ):
            self._consecutive_healthy_ticks = 0

        if not self._connection_subscribed and self._untrusted_since is None:
            self._untrusted_since = as_of

        reason = (
            "ENTRY_DATA_WARMING"
            if self._connection_subscribed
            else f"FEED_{normalized_status}"
        )
        self._snapshot = self._make_snapshot(
            current_price_trusted=False,
            price_exit_allowed=False,
            entry_allowed=False,
            entry_reason=reason,
            operator_critical=self._snapshot.operator_critical,
            critical_reason=self._snapshot.critical_reason,
            as_of=as_of,
        )
        return self._snapshot

    def record_tick(self, tick: ClassifiedTick) -> FeedHealthSnapshot:
        self._refresh_operational_staleness(tick.ingest_ts)
        generation_matches = (
            tick.connection_generation == self._connection_generation
        )
        session_date = (
            trading_date(tick.exchange_ts)
            if tick.timestamp_valid and tick.exchange_ts is not None
            else trading_date(tick.ingest_ts)
        )
        symbol_changed = (
            self._last_symbol is not None and tick.symbol != self._last_symbol
        )
        session_changed = (
            self._last_session_date is not None
            and session_date != self._last_session_date
        )

        entry_age_ok = self._is_staleness_ok(
            tick,
            max_sec=float(
                self._feed_health["max_price_staleness_sec_entry"]
            ),
        )
        monitor_age_ok = self._is_staleness_ok(
            tick,
            max_sec=float(
                self._feed_health["max_price_staleness_sec_monitor"]
            ),
        )

        current_price_trusted = (
            self._connection_subscribed
            and generation_matches
            and tick.identity_valid
            and tick.price_valid
            and tick.timestamp_valid
            and tick.clock_valid
            and monitor_age_ok
        )
        tick_entry_healthy = (
            current_price_trusted
            and entry_age_ok
            and (not self._use_vwap or tick.volume_valid)
        )

        if tick_entry_healthy:
            if symbol_changed or session_changed:
                self._consecutive_healthy_ticks = 1
            else:
                self._consecutive_healthy_ticks += 1
        else:
            self._consecutive_healthy_ticks = 0

        if current_price_trusted:
            self._last_trusted_tick = tick
            self._untrusted_since = None
            operator_critical = False
            critical_reason = None
        else:
            if self._untrusted_since is None:
                self._untrusted_since = tick.ingest_ts
            operator_critical = self._snapshot.operator_critical
            critical_reason = self._snapshot.critical_reason

        entry_allowed = (
            tick_entry_healthy
            and self._consecutive_healthy_ticks
            >= self._required_healthy_ticks
            and self._operational_entry_ready()
            and self._strategy_ready
        )
        entry_reason = self._entry_reason(
            tick=tick,
            generation_matches=generation_matches,
            entry_age_ok=entry_age_ok,
            entry_allowed=entry_allowed,
        )

        self._last_symbol = tick.symbol
        self._last_session_date = session_date
        self._snapshot = self._make_snapshot(
            current_price_trusted=current_price_trusted,
            price_exit_allowed=current_price_trusted,
            entry_allowed=entry_allowed,
            entry_reason=entry_reason,
            operator_critical=operator_critical,
            critical_reason=critical_reason,
            as_of=tick.ingest_ts,
        )
        return self._snapshot

    def on_clock(
        self,
        *,
        now: datetime,
        has_open_position: bool,
    ) -> FeedHealthSnapshot:
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError("Engine clock time must be timezone-aware")
        self._refresh_operational_staleness(now)
        current_price_trusted = False
        entry_age_ok = False
        if (
            self._connection_subscribed
            and self._last_trusted_tick is not None
            and self._last_trusted_tick.connection_generation
            == self._connection_generation
        ):
            current_price_trusted = self._is_staleness_ok_at(
                self._last_trusted_tick,
                now=now,
                max_sec=float(
                    self._feed_health["max_price_staleness_sec_monitor"]
                ),
            )
            entry_age_ok = self._is_staleness_ok_at(
                self._last_trusted_tick,
                now=now,
                max_sec=float(
                    self._feed_health["max_price_staleness_sec_entry"]
                ),
            )

        if not entry_age_ok:
            self._consecutive_healthy_ticks = 0

        entry_allowed = (
            self._snapshot.entry_allowed
            and current_price_trusted
            and entry_age_ok
            and self._operational_entry_ready()
            and self._strategy_ready
        )

        operator_critical = False
        critical_reason: Optional[str] = None
        if has_open_position and not current_price_trusted:
            if self._untrusted_since is None:
                self._untrusted_since = now
            untrusted_seconds = abs(
                (now - self._untrusted_since).total_seconds()
            )
            if untrusted_seconds >= float(
                self._feed_health[
                    "open_position_untrusted_price_critical_sec"
                ]
            ):
                operator_critical = True
                critical_reason = (
                    "OPEN_POSITION_WITHOUT_TRUSTED_PRICE:"
                    f"{untrusted_seconds:.1f}s"
                )
        elif current_price_trusted:
            self._untrusted_since = None

        self._snapshot = self._make_snapshot(
            current_price_trusted=current_price_trusted,
            price_exit_allowed=current_price_trusted,
            entry_allowed=entry_allowed,
            entry_reason=(
                None
                if entry_allowed
                else self._clock_entry_reason(
                    current_price_trusted=current_price_trusted,
                    entry_age_ok=entry_age_ok,
                )
            ),
            operator_critical=operator_critical,
            critical_reason=critical_reason,
            as_of=now,
        )
        return self._snapshot

    def _entry_reason(
        self,
        *,
        tick: ClassifiedTick,
        generation_matches: bool,
        entry_age_ok: bool,
        entry_allowed: bool,
    ) -> Optional[str]:
        if not self._connection_subscribed:
            return "FEED_DISCONNECTED"
        if not self._contract_snapshot_trusted:
            return (
                self._contract_snapshot_reason
                or "CONTRACT_SNAPSHOT_UNTRUSTED"
            )
        if not generation_matches:
            return "STALE_CONNECTION_GENERATION"
        if not tick.identity_valid:
            for reason in (
                "BROKER_TOKEN_MISSING",
                "BROKER_TOKEN_MISMATCH",
                "BROKER_SYMBOL_MISMATCH",
            ):
                if reason in tick.reasons:
                    return reason
            return "UNRESOLVED_INSTRUMENT_IDENTITY"
        if not tick.price_valid:
            return "UNTRUSTED_PRICE"
        if not tick.timestamp_valid:
            if "TIMESTAMP_DUPLICATE_STREAK" in tick.reasons:
                return "TIMESTAMP_DUPLICATE_STREAK"
            if "TIMESTAMP_NON_MONOTONIC" in tick.reasons:
                return "TIMESTAMP_NON_MONOTONIC"
            return "UNTRUSTED_TIMESTAMP"
        if not tick.clock_valid:
            return "CLOCK_DELTA_INVALID"
        if not entry_age_ok:
            return "ENTRY_PRICE_STALE"
        if self._use_vwap and not tick.volume_valid:
            return "VWAP_VOLUME_UNHEALTHY"
        if not self._capital_trusted:
            return self._capital_reason or "MARGIN_UNHEALTHY"
        if not self._reconciliation_trusted:
            return (
                self._reconciliation_reason
                or "BROKER_RECONCILIATION_UNHEALTHY"
            )
        if not self._strategy_ready:
            return self._strategy_readiness_reasons[0]
        if not entry_allowed:
            return (
                f"Entry data warming {self._consecutive_healthy_ticks}/"
                f"{self._required_healthy_ticks}"
            )
        return None

    def _clock_entry_reason(
        self,
        *,
        current_price_trusted: bool,
        entry_age_ok: bool,
    ) -> str:
        if not self._connection_subscribed:
            return "FEED_DISCONNECTED"
        if not self._contract_snapshot_trusted:
            return (
                self._contract_snapshot_reason
                or "CONTRACT_SNAPSHOT_UNTRUSTED"
            )
        if not self._capital_trusted:
            return self._capital_reason or "MARGIN_UNHEALTHY"
        if not self._reconciliation_trusted:
            return (
                self._reconciliation_reason
                or "BROKER_RECONCILIATION_UNHEALTHY"
            )
        if not self._strategy_ready:
            return self._strategy_readiness_reasons[0]
        if not current_price_trusted or not entry_age_ok:
            return "ENTRY_PRICE_STALE"
        if self._consecutive_healthy_ticks < self._required_healthy_ticks:
            return (
                "Entry data warming "
                f"{self._consecutive_healthy_ticks}/"
                f"{self._required_healthy_ticks}"
            )
        return self._snapshot.entry_reason or "ENTRY_HEALTH_CHANGED"

    def _make_snapshot(
        self,
        *,
        current_price_trusted: bool,
        price_exit_allowed: bool,
        entry_allowed: bool,
        entry_reason: Optional[str],
        operator_critical: bool,
        critical_reason: Optional[str],
        as_of: Optional[datetime],
    ) -> FeedHealthSnapshot:
        self._snapshot_sequence += 1
        return FeedHealthSnapshot(
            snapshot_sequence=self._snapshot_sequence,
            connection_generation=self._connection_generation,
            consecutive_healthy_ticks=self._consecutive_healthy_ticks,
            required_healthy_ticks=self._required_healthy_ticks,
            current_price_trusted=current_price_trusted,
            price_exit_allowed=price_exit_allowed,
            entry_allowed=entry_allowed,
            entry_reason=entry_reason,
            operator_critical=operator_critical,
            critical_reason=critical_reason,
            as_of=as_of,
            capital_trusted=self._capital_trusted,
            capital_as_of=self._capital_as_of,
            capital_reason=self._capital_reason,
            reconciliation_trusted=self._reconciliation_trusted,
            reconciliation_as_of=self._reconciliation_as_of,
            reconciliation_reason=self._reconciliation_reason,
            strategy_ready=self._strategy_ready,
            strategy_readiness_reasons=self._strategy_readiness_reasons,
            contract_snapshot_trusted=self._contract_snapshot_trusted,
            contract_snapshot_as_of=self._contract_snapshot_as_of,
            contract_snapshot_reason=self._contract_snapshot_reason,
            live_bid_reason=self._live_bid_reason,
        )

    def _operational_entry_ready(self) -> bool:
        return (
            self._contract_snapshot_trusted
            and self._capital_trusted
            and self._reconciliation_trusted
        )

    def _refresh_operational_staleness(self, now: datetime) -> None:
        if not self._live_profile:
            return
        if self._capital_as_of is None:
            self._capital_trusted = False
            self._capital_reason = "MARGIN_NEVER_OBSERVED"
        elif (
            now - self._capital_as_of
        ).total_seconds() > float(
            self._feed_health["max_margin_staleness_sec"]
        ):
            self._capital_trusted = False
            self._capital_reason = "MARGIN_STALE"

        if self._reconciliation_as_of is None:
            self._reconciliation_trusted = False
            self._reconciliation_reason = (
                "BROKER_RECONCILIATION_NEVER_OBSERVED"
            )
        elif (
            now - self._reconciliation_as_of
        ).total_seconds() > float(
            self._feed_health["max_reconciliation_staleness_sec"]
        ):
            self._reconciliation_trusted = False
            self._reconciliation_reason = "BROKER_RECONCILIATION_STALE"

    def _rebuild_snapshot(self, as_of: datetime) -> FeedHealthSnapshot:
        operational_ready = self._operational_entry_ready()
        all_ready = operational_ready and self._strategy_ready
        entry_allowed = self._snapshot.entry_allowed and all_ready
        entry_reason = self._snapshot.entry_reason
        if not operational_ready:
            entry_reason = (
                self._capital_reason
                if not self._capital_trusted
                else self._reconciliation_reason
            )
        elif not self._strategy_ready:
            entry_reason = self._strategy_readiness_reasons[0]
        self._snapshot = self._make_snapshot(
            current_price_trusted=self._snapshot.current_price_trusted,
            price_exit_allowed=self._snapshot.price_exit_allowed,
            entry_allowed=entry_allowed,
            entry_reason=entry_reason,
            operator_critical=self._snapshot.operator_critical,
            critical_reason=self._snapshot.critical_reason,
            as_of=as_of,
        )
        return self._snapshot

    @staticmethod
    def _require_aware(value: datetime, label: str) -> None:
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError(f"{label} time must be timezone-aware")

    @staticmethod
    def _is_staleness_ok(
        tick: ClassifiedTick,
        *,
        max_sec: float,
    ) -> bool:
        return FeedHealthMonitor._is_staleness_ok_at(
            tick,
            now=tick.ingest_ts,
            max_sec=max_sec,
        )

    @staticmethod
    def _is_staleness_ok_at(
        tick: ClassifiedTick,
        *,
        now: datetime,
        max_sec: float,
    ) -> bool:
        if tick.exchange_ts is None:
            return False
        return abs((now - tick.exchange_ts).total_seconds()) <= max_sec
