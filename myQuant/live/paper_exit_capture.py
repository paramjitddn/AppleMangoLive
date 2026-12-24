"""Buffered, observational companion to the Live Paper replay CSV."""
from collections import deque
from decimal import Decimal
import hashlib
from importlib.util import find_spec
import json
import logging
import math
from pathlib import Path
import queue
import re
import threading
from time import perf_counter_ns
from uuid import uuid4

from myQuant.live.bsl_protection import BslPolicy, round_stop_trigger
from myQuant.live.live_bid import decode_snap_quote_levels
from myQuant.utils.cloud_artifacts import pending_path, unique_final_path
from myQuant.utils.time_utils import session_exit_cutoff


logger = logging.getLogger(__name__)
REFERENCE_LIMIT_GAP = Decimal("1")
MAX_LATENCY_SAMPLES = 20_000


class MarketRecorder:
    """One bounded FIFO for STREAM_PAPER only. The worker owns both files.

    Producers never wait for storage. The finalizers run after the last
    accepted item, even when the queue was full at Stop.
    """

    def __init__(self, capacity, finish_csv=None):
        self.queue = queue.Queue(maxsize=max(1, int(capacity)))
        self.finish_csv = finish_csv
        self.csv_status = None
        self.finish_evidence = None
        self.csv_dropped = self.evidence_dropped = self.failed = 0
        self.peak = 0
        self.stopping = self.timed_out = False
        self.thread = threading.Thread(target=self._run, name="PaperMarketRecorder", daemon=True)
        self.thread.start()

    def submit(self, fn, *args, csv=False):
        if not self.stopping:
            try:
                self.queue.put_nowait((fn, args))
                self.peak = max(self.peak, self.queue.qsize())
                return
            except queue.Full:
                pass
        if csv:
            self.csv_dropped += 1
        else:
            self.evidence_dropped += 1

    def _run(self):
        while True:
            item = self.queue.get()
            if item is None:
                break
            fn, args = item
            try:
                fn(*args)
            except Exception:
                self.failed += 1
                if self.failed == 1:
                    logger.exception("[PAPER RECORDER] Incomplete recording")
            if self.stopping and self.queue.empty():
                break
        for finish in (self.finish_csv, self.finish_evidence):
            if finish:
                try:
                    finish()
                except Exception:
                    self.failed += 1
                    logger.exception("[PAPER RECORDER] Finalization failed")

    def close(self, timeout=5.0):
        # Both producers have stopped. Never wait for a free slot.
        if self.stopping:
            return
        self.stopping = True
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        self.thread.join(timeout)
        if self.thread.is_alive():
            self.timed_out = True
            logger.error("[PAPER RECORDER] Drain timed out, pending=%d", self.queue.qsize())


def _strategy_digest():
    """Local source identity, including uncommitted strategy edits."""
    digest = hashlib.sha256()
    for module in ("core.liveStrategy", "core.signal_generator", "core.empirical_entry_permission",
                   "core.position_manager", "core.transaction_costs", "live.trader"):
        digest.update(Path(find_spec("myQuant." + module).origin).read_bytes())
    return digest.hexdigest()


class PaperExitCapture:
    """Join market observations and paper outcomes by tick and position ID."""

    def __init__(self, tick_path, config, contract, position_manager, *, recorder=None, rules=None):
        source = Path(tick_path)
        self.path = unique_final_path(source.parent, f"{source.stem}_exit_evidence.jsonl")
        self.pending = pending_path(self.path)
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
        self.session_id = uuid4().hex
        self.risk = config["risk"]
        self.policy = BslPolicy.from_risk(self.risk)
        self.last_price_tick = self.signal_price = self.strategy_ready_ns = self.last_price = None
        self.calendar_ready_ns = self.price_ready_ns = self.flatten_ready_ns = None
        self._sales = {}
        self.entries = self.decisions = self.invalid_books = self.missing_timing = 0
        self.token = str(contract.token)
        rules = rules or {}
        match = re.fullmatch(r"NIFTY[0-9]{2}[A-Z]{3}[0-9]{2}([0-9]+)(CE|PE)", contract.symbol)
        self.stream = self.pending.open("x", encoding="utf-8", buffering=65536)
        self.recorder = recorder or MarketRecorder(config["logging"]["async_queue_maxsize"])
        self._owns_recorder = recorder is None
        self._batch = None
        self.written_ticks = 0
        # Keep the operational header independent of frozen observation settings.
        zones = dict(self.risk.get("zone_sizing") or {})
        f32 = zones.pop("f32_observation", {})
        self._write(
            "session", schema=2, profile="STREAM_PAPER", symbol=contract.symbol, token=contract.token,
            paper_session_id=self.session_id, tick_file=source.name,
            config_hash=rules.get("config_hash"),
            entry_rules_sha256=rules.get("entry", {}).get("sha256"),
            avoid_rules_sha256=rules.get("avoid", {}).get("sha256"),
            expiry=str(contract.expiry) if contract.expiry else None,
            side=match[2] if match else None, strike=int(match[1]) if match else None,
            dummy_capital=config["capital"]["dummy_capital"],
            zone_sizing=zones if zones.get("enabled") else None,
            **({"f32_observation": dict(f32)} if f32.get("enabled") else {}),
            risk_settings={k: self.risk.get(k) for k in (
                "first_trade_lots", "base_sl_enabled", "base_sl_points", "bsl_arming_mode",
                "bsl_arming_distance_points", "tp_points", "tp_percents", "cts_timers_seconds",
                "asl_ratchet_enabled", "asl_tp1_risk_reduction_pct", "trail_activation_points",
                "trail_distance_points", "adaptive_stop_loss_enabled", "sl_regression_enabled")},
            live_bid_max_age_sec=config["feed_health"]["live_bid_max_age_sec"],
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
        logger.info("[PAPER EXIT CAPTURE] Recording path=%s", self.path)

    def begin_tick(self):
        # Retain only immutable values until the trading workflow returns.
        self._batch = []
        self.strategy_ready_ns = self.price_ready_ns = self.signal_price = None

    def finish_tick(self):
        events, self._batch = self._batch, None
        self.recorder.submit(self._write_batch, events, perf_counter_ns())

    def _write_batch(self, events, enqueued_ns):
        started_ns = perf_counter_ns()
        for event, fields in events:
            if event == "_quote":
                fields.update(enqueued_ns=enqueued_ns, writer_started_ns=started_ns)
            self._emit(event, fields)

    def _write(self, event, **fields):
        if self._batch is None:
            self.recorder.submit(self._emit, event, fields)
        else:
            self._batch.append((event, fields))

    def _emit(self, event, fields):
        if event == "_quote":
            self._write_tick(**fields)
            return
        if event == "session":
            try:
                fields["strategy_sha256"] = _strategy_digest()
            except (OSError, ImportError, AttributeError, ValueError, TypeError):
                fields["strategy_sha256"] = None
                logger.warning("[PAPER RECORDER] Strategy source unavailable for fingerprint")
        if event == "paper_exit":
            fields["reference_stop_limit"] = self._reference_limit(fields.get("stop_trigger"))
        if event == "paper_entry":
            stop = fields["stop_trigger"]
            if stop is not None:
                level = self.policy.arming_level(
                    Decimal(str(fields["entry_price"])), Decimal(str(stop)),
                    adaptive=not fields["fixed_stop"], tp1_complete=False, tick=self.tick_size)
                fields["reference_arming_level"] = float(level) if level is not None else None
                fields["reference_stop_limit"] = self._reference_limit(stop)
        if event == "position" and fields["state"] is not None:
            state = dict(fields["state"])
            state["entry_at"] = state["entry_at"].isoformat()
            stop = state["stop_trigger"]
            state["reference_stop_limit"] = self._reference_limit(stop)
            if state["cts_deadline"]:
                state["cts_deadline"] = state["cts_deadline"].isoformat()
            fields["state"] = state
        for key in ("observed_at", "risk_at", "exit_at", "entry_at", "cts_deadline"):
            if fields.get(key) is not None:
                fields[key] = fields[key].isoformat()
        self.stream.write(json.dumps({"event": event, **fields}, allow_nan=False) + "\n")

    def _reference_limit(self, stop):
        if stop is None:
            return None
        limit = round_stop_trigger(Decimal(str(stop)), self.tick_size) - REFERENCE_LIMIT_GAP
        return float(limit) if limit > 0 and limit % self.tick_size == 0 else None

    def record_permission(self, audit, decision, signal):
        """After action resolution, join vetoes and approvals to the rule workbook."""
        try:
            self.decisions += 1
            self._write("permission", tick=self.tick_count, entry_decision_id=audit.entry_decision_id,
                        decision_ready_ns=self.strategy_ready_ns, permission_allowed=decision.allowed,
                        permission_lots=decision.lots, reason=decision.reason,
                        **({"zone_sizing": decision.telemetry["zone_sizing"]}
                           if "zone_sizing" in (getattr(decision, "telemetry", None) or {}) else {}),
                        signal=signal.action if signal is not None else None)
        except Exception:
            self.recorder.evidence_dropped += 1

    def committed(self, position, action_ns, committed_ns, *, requested_lots=None,
                  stop_override=None, trade=None):
        """In-memory paper ledger timestamps, never broker ACKs or fills."""
        try:
            if trade is None:
                self.entries += 1
                fixed = (stop_override is None and not self.risk.get("adaptive_stop_loss_enabled")
                         and not self.risk.get("sl_regression_enabled"))
                self._write("paper_entry", tick=self.tick_count if self._batch is not None else None,
                            position_id=position.position_id, entry_decision_id=position.entry_decision_id,
                            first_trade=self.manager.entries_opened_on(position.entry_time) == 1,
                            entry_at=position.entry_time, signal_price=self.signal_price,
                            reference_buy_limit=self.last_price if self._batch is not None else None,
                            entry_price=position.entry_price, quantity=position.initial_quantity,
                            requested_quantity=requested_lots * position.lot_size if requested_lots else None,
                            stop_trigger=position.stop_loss_price if position.base_sl_enabled else None,
                            fixed_stop=fixed, decision_ready_ns=self.strategy_ready_ns,
                            action_ns=action_ns, committed_ns=committed_ns)
            else:
                ready = self.flatten_ready_ns or self.calendar_ready_ns or self.price_ready_ns
                self._sales[trade.trade_id] = dict(
                    decision_ready_ns=ready or (self.strategy_ready_ns if self._batch is not None else None),
                    action_ns=action_ns, committed_ns=committed_ns, price_tick=self.last_price_tick,
                    quantity_before=position.current_quantity + trade.quantity,
                    remaining_quantity=position.current_quantity, cts_deadline=position.cts_leg_expiry_time,
                    targets=tuple(position.tp_levels),
                    stop_trigger=position.stop_loss_price if position.base_sl_enabled else None,
                    trailing_stop=position.trailing_stop_price if position.trailing_activated else None)
                self.calendar_ready_ns = None
        except Exception:
            self.recorder.evidence_dropped += 1

    def record_tick(self, tick, health, position_id, market_timing_ns=None):
        self.tick_count += 1
        if health.price_exit_allowed:
            self.last_price_tick = self.tick_count
            self.last_price = tick.price
        self._write("_quote", number=self.tick_count, tick=tick, health=health,
                    position_id=position_id, market_timing_ns=market_timing_ns)

    def _write_tick(self, number, tick, health, position_id, market_timing_ns,
                    enqueued_ns=None, writer_started_ns=None):
        if tick.identity_valid and tick.exchange_ts is not None and not tick.clock_valid:
            if tick.ingest_ts >= tick.exchange_ts:
                self._late_ticks += 1
            else:
                self._future_ticks += 1
        callback = queued = engine = None
        if market_timing_ns is not None:
            callback, queued, engine = market_timing_ns
            if callback <= queued <= engine:
                self._transport_samples.append((queued - callback, engine - queued))
                self._transport_total += 1
                if self._last_callback is not None and callback >= self._last_callback:
                    gap = callback - self._last_callback
                    self._max_callback_gap_ns = max(self._max_callback_gap_ns or 0, gap)
                self._last_callback = max(self._last_callback or callback, callback)
        if callback is None or not callback <= queued <= engine:
            self.missing_timing += 1
        raw = tick.raw
        mode = raw.get("subscription_mode")
        bids = asks = []
        if not tick.identity_valid or raw.get("exchange_type") != 2 or raw.get("token") != self.token:
            status = "INVALID_IDENTITY"
        elif mode != 3:
            status = "SNAPQUOTE_REQUIRED"
        else:
            try:
                buy, sell = decode_snap_quote_levels(raw, self.tick_size)
            except (ValueError, ArithmeticError):
                status = "INVALID_DEPTH"
            else:
                bids = [(float(p), buy[p]) for p in sorted(buy, reverse=True)]
                asks = [(float(p), sell[p]) for p in sorted(sell)]
                status = "OBSERVED" if bids else "EMPTY_BID"
        if not bids or not asks:
            self.invalid_books += 1
        ask_status = ("OBSERVED" if asks else "EMPTY_ASK") if status in ("OBSERVED", "EMPTY_BID") else status
        bid_price, bid_quantity = bids[0] if bids else (None, None)
        ask_price, ask_quantity = asks[0] if asks else (None, None)
        # These are circuit fields carried by the stream. The LPP floor
        # requires independent authoritative evidence.
        circuit_prices = {}
        for key in ("lower_circuit_limit", "upper_circuit_limit"):
            value = raw.get(key)
            if type(value) is int and value > 0:
                circuit_prices[key] = value / 100
        sequence = raw.get("sequence_number")
        self._emit("tick", dict(
            tick=number, position_id=position_id, symbol=tick.symbol,
            exchange_at=tick.exchange_ts.isoformat() if tick.exchange_ts is not None else None,
            observed_at=tick.ingest_ts, ltp=tick.price if tick.price_valid else None,
            quote_age_ms=round((tick.ingest_ts - tick.exchange_ts).total_seconds() * 1000, 3)
            if tick.exchange_ts is not None else None,
            connection_generation=tick.connection_generation,
            broker_sequence=sequence if type(sequence) is int else None,
            subscription_mode=mode if type(mode) is int else None,
            price_exit_allowed=health.price_exit_allowed, tick_reasons=tick.reasons,
            callback_ns=callback, queued_ns=queued, engine_ns=engine,
            evidence_enqueued_ns=enqueued_ns, writer_started_ns=writer_started_ns,
            bid_status=status, best_bid=bid_price, best_bid_quantity=bid_quantity,
            ask_status=ask_status, best_ask=ask_price, best_ask_quantity=ask_quantity,
            bids=bids, asks=asks, **circuit_prices,
        ))
        self.written_ticks += 1

    def record_feed_health(self, health, position_id):
        key = (health.connection_generation, health.entry_allowed, health.entry_reason,
               health.price_exit_allowed, health.operator_critical, position_id)
        if key == self._feed_key:
            return
        self._feed_key = key
        self._write(
            "feed_health", observed_at=health.as_of, position_id=position_id,
            connection_generation=health.connection_generation, entry_allowed=health.entry_allowed,
            entry_reason=health.entry_reason, price_exit_allowed=health.price_exit_allowed,
            operator_critical=health.operator_critical, critical_reason=health.critical_reason,
        )

    def record_risk(self, at, *, stage="change"):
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
        open_loss, entry_cost = self.manager.open_paper_costs() if realized is not None else (None, None)
        status = dict(status)
        if "extensions" in status:
            status["extensions"] = list(status["extensions"])
        self._write(
            "daily_risk", stage=stage, risk_at=at,
            open_positions=open_positions, realized_net_pnl=realized,
            open_loss_pnl=open_loss, unallocated_entry_charges=entry_cost,
            minimum_trusted_remaining_observed=self._minimum_remaining, **status,
        )

    def record_position(self, position_id, at, *, tick=None):
        observed_at = at
        for trade in self.manager.completed_trades[self.trades_seen:]:
            self.exit_count += 1
            self._write("paper_exit", tick=tick, observed_at=observed_at,
                        position_id=trade.position_id, trade_id=trade.trade_id,
                        reason=trade.exit_reason, quantity=trade.quantity,
                        simulated_price=trade.exit_price, exit_at=trade.exit_time,
                        entry_decision_id=trade.entry_decision_id, gross_pnl=trade.gross_pnl,
                        commission=trade.commission, net_pnl=trade.net_pnl,
                        **self._sales.pop(trade.trade_id, {}))
        self.trades_seen = len(self.manager.completed_trades)
        position = self.manager.positions.get(position_id)
        state = None
        if position is not None:
            stop = position.stop_loss_price if position.base_sl_enabled else None
            if stop is not None and not math.isfinite(stop):
                stop = None
            state = dict(
                position_id=position.position_id, entry_at=position.entry_time,
                entry_price=position.entry_price, initial_quantity=position.initial_quantity,
                remaining_quantity=position.current_quantity, stop_trigger=stop,
                entry_decision_id=position.entry_decision_id, cts_deadline=position.cts_leg_expiry_time,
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
        end = dict(ticks=self.tick_count, simulated_exits=self.exit_count, reason=reason,
                   observed_at=at, stop_requested_at=requested_at.isoformat() if requested_at else None,
                   open_positions=len(self.manager.positions), completion_blockers=tuple(blockers))
        self.recorder.finish_evidence = lambda: self._finish(end)
        if self._owns_recorder:
            self.recorder.close()

    def _finish(self, end):
        writer = self.recorder
        try:
            self._summary(end)
        finally:
            self.stream.close()
        if not writer.timed_out and not writer.failed and not writer.evidence_dropped:
            self.pending.replace(self.path)
        logger.info("[PAPER EXIT CAPTURE] ticks=%d written=%d dropped_batches=%d errors=%d",
                    self.tick_count, self.written_ticks, writer.evidence_dropped, writer.failed)

    def _summary(self, end):
        self._emit("latency_summary", dict(
            timed_ticks=self._transport_total, sampled_ticks=len(self._transport_samples),
            late_ticks=self._late_ticks, future_dated_ticks=self._future_ticks,
            callback_to_queue_ms=self._latency_ms(row[0] for row in self._transport_samples),
            queue_to_engine_ms=self._latency_ms(row[1] for row in self._transport_samples),
            longest_callback_gap_ms=round(self._max_callback_gap_ns / 1_000_000, 3)
            if self._max_callback_gap_ns is not None else None,
        ))
        writer = self.recorder
        end.update(simulated_entries=self.entries, permission_decisions=self.decisions,
                   ticks_without_two_sided_depth=self.invalid_books, missing_timing=self.missing_timing,
                   recorded_ticks=self.written_ticks, dropped_csv=writer.csv_dropped,
                   dropped_evidence_batches=writer.evidence_dropped, recorder_errors=writer.failed,
                   recorder_peak=writer.peak, drain_timeout=writer.timed_out)
        if writer.csv_status:
            status = writer.csv_status()
            end.update(csv_attempted=status["attempted"], csv_written=status["written"],
                       csv_complete=status["csv_complete"])
        end["recording_complete"] = (
            end.get("csv_complete", True) and end.get("csv_written", self.tick_count) == self.tick_count
            and self.tick_count == self.written_ticks and not writer.evidence_dropped
            and not writer.failed and not writer.timed_out)
        self._emit("session_end", end)
