"""Buffered, observational companion to the Live Paper replay CSV."""
from collections import deque
from decimal import Decimal
import json
import logging
import math
from pathlib import Path

from myQuant.live.bsl_protection import round_stop_trigger
from myQuant.live.live_bid import decode_snap_quote_depth
from myQuant.utils.cloud_artifacts import pending_path, unique_final_path
from myQuant.utils.time_utils import session_exit_cutoff


logger = logging.getLogger(__name__)
REFERENCE_LIMIT_GAP = Decimal("1")
MAX_LATENCY_SAMPLES = 20_000


class PaperExitCapture:
    """Join market observations and paper outcomes by tick and position ID."""

    def __init__(self, tick_path, config, contract, position_manager):
        source = Path(tick_path)
        self.path = unique_final_path(source.parent, f"{source.stem}_exit_evidence.jsonl")
        self.pending = pending_path(self.path)
        self.stream = self.pending.open("x", encoding="utf-8", buffering=65536)
        self.manager = position_manager
        self.tick_size = Decimal(str(contract.tick_size))
        self.tick_count = 0
        self.exit_count = 0
        self.trades_seen = len(position_manager.completed_trades)
        self.position_state = None
        self._risk_key = None
        self._minimum_remaining = None
        self._feed_key = None
        self._transport_samples = deque(maxlen=MAX_LATENCY_SAMPLES)
        self._transport_total = 0
        self._last_callback = None
        self._max_callback_gap_ns = None
        self._late_ticks = 0
        self._future_ticks = 0
        self._write(
            "session", schema=1, profile="STREAM_PAPER", symbol=contract.symbol, token=contract.token,
            feed=config["data_source"]["feed_type"], price_unit="INR",
            lot_size=contract.lot_size, tick_size=float(self.tick_size),
            reference_stop_limit_gap=float(REFERENCE_LIMIT_GAP), executions="simulated",
            daily_loss_limit_percent=config["risk"]["daily_loss_limit_percent"],
            risk_per_trade_percent=config["risk"]["risk_per_trade_percent"],
            market_cutoff=session_exit_cutoff(config["session"]).isoformat(timespec="minutes"),
            market_timezone=config["session"]["timezone"],
            paper_one_hour_limit=config.get("paper_one_hour_limit", False),
            warmup_minutes=config["session"]["startup_warmup_minutes"],
            cascading_cts_enabled=config["risk"]["cascading_cts_enabled"],
            trailing_stop_enabled=config["risk"]["use_trail_stop"],
            max_clock_delta_sec=config["feed_health"]["max_clock_delta_sec"],
            max_entry_price_age_sec=config["feed_health"]["max_price_staleness_sec_entry"],
            max_exit_price_age_sec=config["feed_health"]["max_price_staleness_sec_monitor"],
        )
        if self.stream is not None:
            logger.info("[PAPER EXIT CAPTURE] Recording path=%s", self.path)

    def _write(self, event, **fields):
        if self.stream is None:
            return
        try:
            self.stream.write(json.dumps({"event": event, **fields}, allow_nan=False) + "\n")
        except (OSError, TypeError, ValueError):
            logger.exception("[PAPER EXIT CAPTURE] Incomplete evidence path=%s", self.pending)
            try:
                self.stream.close()
            except OSError:
                logger.exception("[PAPER EXIT CAPTURE] Could not close incomplete evidence")
            self.stream = None

    def record_tick(self, tick, health, position_id, market_timing_ns=None):
        if self.stream is None:
            return
        self.tick_count += 1
        if tick.identity_valid and tick.exchange_ts is not None and not tick.clock_valid:
            if tick.ingest_ts >= tick.exchange_ts:
                self._late_ticks += 1
            else:
                self._future_ticks += 1
        if market_timing_ns is not None:
            callback, queued, engine = market_timing_ns
            if callback <= queued <= engine:
                self._transport_samples.append((queued - callback, engine - queued))
                self._transport_total += 1
                if self._last_callback is not None and callback >= self._last_callback:
                    gap = callback - self._last_callback
                    self._max_callback_gap_ns = max(self._max_callback_gap_ns or 0, gap)
                self._last_callback = max(self._last_callback or callback, callback)
        raw = tick.raw
        mode = raw.get("subscription_mode")
        bid_price = bid_quantity = None
        if not tick.identity_valid:
            status = "INVALID_IDENTITY"
        elif mode != 3:
            status = "SNAPQUOTE_REQUIRED"
        else:
            try:
                book = decode_snap_quote_depth(raw, self.tick_size)
            except (ValueError, ArithmeticError):
                status = "INVALID_DEPTH"
            else:
                status = "EMPTY_BID" if book.bid is None else "OBSERVED"
                if book.bid is not None:
                    bid_price, bid_quantity = float(book.bid[0]), book.bid[1]
        # These are circuit fields carried by the stream. The LPP floor
        # requires independent authoritative evidence.
        circuit_prices = {}
        for key in ("lower_circuit_limit", "upper_circuit_limit"):
            value = raw.get(key)
            if type(value) is int and value > 0:
                circuit_prices[key] = value / 100
        sequence = raw.get("sequence_number")
        self._write(
            "tick", tick=self.tick_count, position_id=position_id, symbol=tick.symbol,
            exchange_at=tick.exchange_ts.isoformat() if tick.exchange_ts is not None else None,
            observed_at=tick.ingest_ts.isoformat(), ltp=tick.price if tick.price_valid else None,
            quote_age_ms=round((tick.ingest_ts - tick.exchange_ts).total_seconds() * 1000, 3)
            if tick.exchange_ts is not None else None,
            connection_generation=tick.connection_generation,
            broker_sequence=sequence if type(sequence) is int else None,
            subscription_mode=mode if type(mode) is int else None,
            price_exit_allowed=health.price_exit_allowed, tick_reasons=tick.reasons,
            bid_status=status, best_bid=bid_price, best_bid_quantity=bid_quantity, **circuit_prices,
        )

    def record_feed_health(self, health, position_id):
        if self.stream is None:
            return
        key = (health.connection_generation, health.entry_allowed, health.entry_reason,
               health.price_exit_allowed, health.operator_critical, position_id)
        if key == self._feed_key:
            return
        self._feed_key = key
        self._write(
            "feed_health", observed_at=health.as_of.isoformat(), position_id=position_id,
            connection_generation=health.connection_generation, entry_allowed=health.entry_allowed,
            entry_reason=health.entry_reason, price_exit_allowed=health.price_exit_allowed,
            operator_critical=health.operator_critical, critical_reason=health.critical_reason,
        )

    def record_risk(self, at, *, stage="change"):
        if self.stream is None:
            return
        status = self.manager.daily_risk_status
        remaining = status.get("remaining")
        if status.get("valuation_trusted") and remaining is not None:
            if self._minimum_remaining is None or remaining < self._minimum_remaining:
                self._minimum_remaining = remaining
        open_positions = len(self.manager.positions)
        key = (status.get("trading_date"), status.get("initialized"), status.get("warning"),
               status.get("paused"), status.get("valuation_trusted"),
               status.get("authorized_limit"), status.get("reason"), open_positions)
        if stage == "change" and key == self._risk_key:
            return
        self._risk_key = key
        realized = self.manager.daily_realized_pnl(at) if at is not None and status.get("initialized") else None
        self._write(
            "daily_risk", stage=stage, risk_at=at.isoformat() if at is not None else None,
            open_positions=open_positions, realized_net_pnl=realized,
            open_loss_pnl=status["assessed_pnl"] - realized if realized is not None else None,
            minimum_trusted_remaining_observed=self._minimum_remaining, **status,
        )

    def record_position(self, position_id, at, *, tick=None):
        observed_at = at.isoformat() if at is not None else None
        for trade in self.manager.completed_trades[self.trades_seen:]:
            self.exit_count += 1
            self._write("paper_exit", tick=tick, observed_at=observed_at,
                        position_id=trade.position_id, trade_id=trade.trade_id,
                        reason=trade.exit_reason, quantity=trade.quantity,
                        simulated_price=trade.exit_price, exit_at=trade.exit_time.isoformat(),
                        net_pnl=trade.net_pnl)
        self.trades_seen = len(self.manager.completed_trades)
        position = self.manager.positions.get(position_id)
        state = None
        if position is not None:
            stop = position.stop_loss_price if position.base_sl_enabled else None
            if stop is not None and not math.isfinite(stop):
                stop = None
            limit = (round_stop_trigger(Decimal(str(stop)), self.tick_size) - REFERENCE_LIMIT_GAP
                     if stop is not None else None)
            state = dict(
                position_id=position.position_id, entry_at=position.entry_time.isoformat(),
                entry_price=position.entry_price, initial_quantity=position.initial_quantity,
                remaining_quantity=position.current_quantity, stop_trigger=stop,
                reference_stop_limit=float(limit) if limit is not None and limit > 0
                and limit % self.tick_size == 0 else None,
                trailing_stop=position.trailing_stop_price if position.trailing_activated else None,
                targets=list(position.tp_levels), targets_executed=list(position.tp_executed),
            )
        if state != self.position_state:
            self.position_state = state
            self._write("position", tick=tick, observed_at=observed_at, state=state)

    @staticmethod
    def _latency_ms(samples):
        ordered = sorted(samples)
        if not ordered:
            return None
        return {
            name: round(ordered[math.ceil(len(ordered) * fraction) - 1] / 1_000_000, 3)
            for name, fraction in (("p50", 0.50), ("p95", 0.95), ("max", 1.0))
        }

    def close(self, *, at, reason, requested_at, blockers):
        if self.stream is None:
            return
        self._write(
            "latency_summary", timed_ticks=self._transport_total, sampled_ticks=len(self._transport_samples),
            late_ticks=self._late_ticks, future_dated_ticks=self._future_ticks,
            callback_to_queue_ms=self._latency_ms(row[0] for row in self._transport_samples),
            queue_to_engine_ms=self._latency_ms(row[1] for row in self._transport_samples),
            longest_callback_gap_ms=round(self._max_callback_gap_ns / 1_000_000, 3)
            if self._max_callback_gap_ns is not None else None,
        )
        self._write(
            "session_end", ticks=self.tick_count, simulated_exits=self.exit_count,
            reason=reason, observed_at=at.isoformat() if at is not None else None,
            stop_requested_at=requested_at.isoformat() if requested_at is not None else None,
            open_positions=len(self.manager.positions), completion_blockers=blockers,
        )
        if self.stream is None:
            return
        try:
            self.stream.close()
            self.pending.replace(self.path)
        except OSError:
            logger.exception("[PAPER EXIT CAPTURE] Could not publish evidence path=%s", self.pending)
        else:
            logger.info("[PAPER EXIT CAPTURE] Complete path=%s ticks=%d exits=%d",
                        self.path, self.tick_count, self.exit_count)
        finally:
            self.stream = None
