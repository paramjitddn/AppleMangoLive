"""Buffered, observational companion to the Live Paper replay CSV."""
from decimal import Decimal
import json
import logging
import math
from pathlib import Path

from myQuant.live.bsl_protection import round_stop_trigger
from myQuant.live.live_bid import decode_snap_quote_depth
from myQuant.utils.cloud_artifacts import pending_path, unique_final_path


logger = logging.getLogger(__name__)
REFERENCE_LIMIT_GAP = Decimal("1")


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
        self._write(
            "session", schema=1, profile="STREAM_PAPER", symbol=contract.symbol, token=contract.token,
            feed=config["data_source"]["feed_type"], price_unit="INR",
            lot_size=contract.lot_size, tick_size=float(self.tick_size),
            reference_stop_limit_gap=float(REFERENCE_LIMIT_GAP), executions="simulated",
            daily_loss_limit_percent=config["risk"]["daily_loss_limit_percent"],
            risk_per_trade_percent=config["risk"]["risk_per_trade_percent"],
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

    def record_tick(self, tick, health, position_id):
        self.tick_count += 1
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

    def record_position(self, position_id, at, *, tick=None):
        observed_at = at.isoformat() if at is not None else None
        for trade in self.manager.completed_trades[self.trades_seen:]:
            self.exit_count += 1
            self._write("paper_exit", tick=tick, observed_at=observed_at,
                        position_id=trade.position_id, trade_id=trade.trade_id,
                        reason=trade.exit_reason, quantity=trade.quantity,
                        simulated_price=trade.exit_price, exit_at=trade.exit_time.isoformat())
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

    def close(self):
        self._write("session_end", ticks=self.tick_count, simulated_exits=self.exit_count)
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
