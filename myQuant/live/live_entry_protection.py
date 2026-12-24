"""Engine-owned offline BUY, protection and target handoffs."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import logging
from threading import Event, Thread

from myQuant.core.events import WorkingEntryCheck
from myQuant.core.position_manager import ExitReason, take_profit_quantity
from myQuant.live.angel_buy_cancellation import AngelBuyCancellation, CancellationOutcome, CancellationResult
from myQuant.live.angel_limit_placement import AngelLimitPlacement, PlacementOutcome, PlacementResult
from myQuant.live.angel_limit_modification import AngelLimitModification
from myQuant.live.angel_policy import IST, validate_stop_limit_gap
from myQuant.live.bsl_protection import (
    BSL_EXIT, INITIAL_BSL, INITIAL_BSL_REJECTED, TP1_RATCHET, BslPolicy, BslProgress, BslState,
    advance_bsl, broker_stop_progress, round_stop_trigger, tp1_complete, tp1_executions,
)
from myQuant.live.execution_contract import InitialProtection, OrderKind, OrderRequest, Side, decimal_value, integer
from myQuant.live.execution_journal import (
    BrokerWriteThrottled, FlattenCancelReservation, JournalError, ProtectiveSellReservation, active_trade_orders,
)
from myQuant.live.live_flatten import (
    PARTIAL_BUY_EXIT, advance_live_flatten, strategy_flatten_requires_bid, working_partial_buy,
)
from myQuant.live.strategy_reduction import recover_legacy_reduction
from myQuant.live.tp2_handoff import TargetHandoffState, advance_direct_tp1, advance_tp1, advance_tp2


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProtectiveSellDispatchResult:
    reservation: ProtectiveSellReservation
    result: PlacementResult


@dataclass(frozen=True)
class FlattenCancelDispatchResult:
    reservation: FlattenCancelReservation
    result: CancellationResult | None
    not_sent_reason: str = ""


class _ProtectiveSellNotSent(Exception):
    pass


class LiveEntryProtection:
    def __init__(self, trader, client, *, stop_limit_gap, buy_working_seconds=None,
                 tp1_working_seconds=None, tp2_working_seconds=None, automatic_flatten=False,
                 protective_price_floor=None, protective_modification_unavailable=None,
                 protective_sell_clock=None, recheck_working_buy=False, trailing_and_cts=False,
                 strategy_close=False):
        self.trader = trader
        self.risk = trader._live_risk
        self.contract = self.risk.contract
        self.journal = trader.intent_journal
        journal_state = self.journal.state
        self.account_id = journal_state['account_id']
        risk = trader.config['risk']
        if not risk['base_sl_enabled']:
            raise ValueError('The offline BUY-to-BSL reference requires base protection')
        self.arming_policy = BslPolicy.from_risk(risk)
        saved_entry = journal_state['orders'].get(journal_state['entry_claim'], {})
        saved_delay = saved_entry.get('initial_protection', {}).get('arming_distance')
        if (self.arming_policy.mode == 'DELAYED' or saved_delay is not None) and not automatic_flatten:
            raise ValueError('Delayed fixed BSL requires automatic Flatten for a breach before arming')
        self.default_distance = risk['base_sl_points']
        self.limit_gap = decimal_value(stop_limit_gap, 'initial stop limit gap', positive=True)
        if self.limit_gap % self.contract.tick_size:
            raise ValueError('The initial stop limit gap must be tick-aligned')
        self.buy_working_window = None
        if buy_working_seconds is not None:
            integer(buy_working_seconds, 'offline BUY working window', positive=True)
            self.buy_working_window = timedelta(seconds=buy_working_seconds)
        if recheck_working_buy and (self.buy_working_window is None or not automatic_flatten):
            raise ValueError('Working BUY permission requires a bounded BUY window and automatic Flatten')
        self.recheck_working_buy = recheck_working_buy
        self._working_entry_reference = None
        if tp1_working_seconds is not None:
            integer(tp1_working_seconds, 'offline TP1 working window', positive=True)
            if not risk['asl_ratchet_enabled']:
                raise ValueError('The offline TP1 reference requires the post-fill ratchet')
        if tp2_working_seconds is not None:
            integer(tp2_working_seconds, 'offline TP2 working window', positive=True)
            if tp1_working_seconds is None or len(trader.position_manager.tp_points) != 2:
                raise ValueError('The offline TP2 reference requires TP1 and a final TP2 level')
        self.tp1_working_seconds = tp1_working_seconds
        self.tp2_working_seconds = tp2_working_seconds
        self.automatic_flatten = automatic_flatten
        if trailing_and_cts and not automatic_flatten:
            raise ValueError('Trailing and CTS exits require automatic Flatten')
        self.trailing_and_cts = trailing_and_cts
        if not automatic_flatten and (strategy_close or saved_entry.get('reduction', {}).get('outcome', 'NONE') is None):
            raise ValueError('Strategy exit recovery requires automatic Flatten')
        if not strategy_close and 'strategy_close' in saved_entry:
            raise ValueError('Recover the pending strategy CLOSE with its offline composition')
        self.strategy_close = strategy_close
        self._last_reduction_fill = None
        if protective_price_floor is not None and (not automatic_flatten or not callable(protective_price_floor)):
            raise ValueError('Protective repricing requires automatic flatten and a price-floor provider')
        if protective_modification_unavailable is not None and (
                protective_price_floor is None or not callable(protective_modification_unavailable)):
            raise ValueError('Protective replacement requires repricing and an order-specific evidence provider')
        self.protective_price_floor = protective_price_floor
        self.protective_modification_unavailable = protective_modification_unavailable
        self.protective_modification = (AngelLimitModification(client, account_id=self.account_id)
                                        if protective_price_floor is not None else None)
        self.placement = AngelLimitPlacement(client, account_id=self.account_id, contract=self.contract)
        self.cancellation = AngelBuyCancellation(client, account_id=self.account_id)
        self.progress = BslProgress(BslState.FLAT, 0)
        self.tp1_progress = TargetHandoffState.IDLE
        self.tp2_progress = TargetHandoffState.IDLE
        self._tp2_retry_below = None
        self._on_first_fill = None
        self._last_entry_quantity = None
        self._logged = None
        self._protective_sell_clock = protective_sell_clock
        self._protective_sell_thread: Thread | None = None
        self._skip_unstarted_stop = Event()
        self._sell_worker_closed = Event()

    def _request_refresh(self):
        self.trader.source.request_account_refresh(force=True)

    @property
    def protective_sell_pending(self):
        return self._protective_sell_thread is not None

    def _submit_protective_sell(self, request, at, bid=None):
        if self._sell_worker_closed.is_set():
            raise JournalError('The protective SELL worker is closed')
        if self.protective_sell_pending:
            raise JournalError('A protective SELL write is already outstanding')
        if request.kind is OrderKind.LIMIT and bid is None:
            raise JournalError('The Flatten LIMIT requires its authorizing bid')
        reservation = self.journal.reserve_protective_sell(
            request, at=at, account_view=self.trader.broker_account_view,
        )
        self._skip_unstarted_stop.clear()
        generation = self.trader._live_bid.generation
        try:
            self._start_protective_write(self._send_protective_sell, reservation, bid, generation)
        except RuntimeError as exc:
            self.journal.finish_protective_sell(
                reservation, PlacementResult(PlacementOutcome.NOT_SENT, reason='Dispatch thread could not start'),
            )
            raise JournalError('Protective SELL dispatch thread could not start') from exc

    def _start_protective_write(self, target, *args):
        thread = Thread(target=target, args=args, name='protective-sell-dispatch', daemon=False)
        thread.start()
        self._protective_sell_thread = thread

    def _check_protective_dispatch(self, reservation, now):
        if self.trader.broker_account_view(now) is not reservation.view:
            raise _ProtectiveSellNotSent('Broker account view was superseded before dispatch')
        if self._sell_worker_closed.is_set():
            raise _ProtectiveSellNotSent('Shutdown superseded dispatch')

    def _submit_flatten_stop_cancel(self, intent_id, at, bid=None):
        self._submit_flatten_cancel(self.journal.cancel_live_flatten_stop, intent_id, at=at, bid=bid)

    def _submit_partial_buy_cancel(self, at):
        self._submit_flatten_cancel(self.journal.cancel_live_entry, at=at)

    def _submit_flatten_cancel(self, reserve, *args, at, bid=None):
        if self._sell_worker_closed.is_set():
            raise JournalError('The protective SELL worker is closed')
        if self.protective_sell_pending:
            raise JournalError('A protective SELL write is already outstanding')
        reservation = reserve(
            self.cancellation, *args, at=at, account_view=self.trader.broker_account_view,
            request_refresh=self._request_refresh, defer=True,
        )
        if reservation is None:
            return
        try:
            self._start_protective_write(self._send_flatten_cancel, reservation, bid, self.trader._live_bid.generation)
        except RuntimeError as exc:
            self.journal.finish_flatten_cancel(
                reservation, None, not_sent_reason='Dispatch thread could not start',
            )
            raise JournalError('Flatten cancellation thread could not start') from exc

    def _check_dispatch_bid(self, bid, generation, now):
        if bid is not None:
            age = (now - bid.as_of).total_seconds()
            max_age = float(self.trader.config['feed_health']['live_bid_max_age_sec'])
            if generation != self.trader.source.connection_generation or not 0 <= age <= max_age:
                raise _ProtectiveSellNotSent('The authorizing Flatten bid expired or lost its connection')

    def _send_flatten_cancel(self, reservation, bid=None, generation=None):
        def check_fence():
            now = self._protective_sell_clock()
            self._check_protective_dispatch(reservation, now)
            self._check_dispatch_bid(bid, generation, now)

        not_sent_reason = ""
        try:
            result = self.cancellation.cancel_order(
                reservation.order_id, variety=reservation.variety, unique_order_id=reservation.unique_order_id,
                before_send=check_fence,
            )
        except _ProtectiveSellNotSent as exc:
            result = None
            not_sent_reason = str(exc)
        except Exception:
            result = CancellationResult(CancellationOutcome.UNKNOWN)
        self.trader._engine_events.put(FlattenCancelDispatchResult(reservation, result, not_sent_reason))

    def _send_protective_sell(self, reservation, bid, generation):
        """Transport owns this one SDK call. The engine owns the journal and state."""
        stop = reservation.request.kind is OrderKind.STOP_LIMIT

        def check_fence():
            now = self._protective_sell_clock()
            self._check_protective_dispatch(reservation, now)
            if stop and self._skip_unstarted_stop.is_set():
                raise _ProtectiveSellNotSent('Flatten superseded dispatch')
            self._check_dispatch_bid(bid, generation, now)

        try:
            dispatch = self.placement.place_protection if stop else self.placement.place
            result = dispatch(reservation.request, at=self._protective_sell_clock(), before_send=check_fence)
        except _ProtectiveSellNotSent as exc:
            result = PlacementResult(PlacementOutcome.NOT_SENT, reason=str(exc))
        except Exception as exc:
            result = PlacementResult(PlacementOutcome.SUBMISSION_UNKNOWN,
                                     reason=f'Protective SELL dispatch failed: {type(exc).__name__}')
        self.trader._engine_events.put(ProtectiveSellDispatchResult(reservation, result))

    def complete_protective_sell(self, event, at):
        self._protective_sell_thread = None
        try:
            if isinstance(event, FlattenCancelDispatchResult):
                self.journal.finish_flatten_cancel(
                    event.reservation, event.result, not_sent_reason=event.not_sent_reason,
                )
            else:
                self.journal.finish_protective_sell(event.reservation, event.result)
                if (event.reservation.request.reason == INITIAL_BSL
                        and event.result.outcome is PlacementOutcome.REJECTED
                        and self._flatten_rejected_initial_stop(self.journal.state, at)):
                    return
        except JournalError as exc:
            logger.error('[PROTECTIVE SELL DISPATCH] could not apply result: %s', exc)
        try:
            self._request_refresh()
        except Exception:
            logger.warning('[PROTECTIVE SELL DISPATCH] could not queue broker reconciliation')

    def close_protective_sell_worker(self):
        self._sell_worker_closed.set()
        if self._protective_sell_thread is not None:
            # On abnormal exit the durable UNKNOWN remains available for recovery.
            self._protective_sell_thread.join()
            self._protective_sell_thread = None

    def advance_flatten(self, at):
        if self.protective_sell_pending:
            self._skip_unstarted_stop.set()
            return
        bid = self.trader._live_bid.current(at, self.trader.source.connection_generation,
                                           self.trader.feed_health_monitor)
        stop_cancel = None
        if self._protective_sell_clock is not None:
            objective = self.journal.state['flatten']
            cancel_bid = bid if objective and strategy_flatten_requires_bid(objective) else None

            def stop_cancel(intent_id, when):
                self._submit_flatten_stop_cancel(intent_id, when, cancel_bid)

        try:
            advance_live_flatten(
                self.trader, self.placement, self.cancellation, contract=self.contract, at=at, bid=bid,
                protective_modification=self.protective_modification, protective_price_floor=self.protective_price_floor,
                protective_modification_unavailable=self.protective_modification_unavailable,
                submit_flatten=self._submit_protective_sell if self._protective_sell_clock is not None else None,
                cancel_stop=stop_cancel,
                cancel_partial_buy=self._submit_partial_buy_cancel if self._protective_sell_clock is not None else None,
            )
        except BrokerWriteThrottled:
            self._request_refresh()
        except JournalError as exc:
            logger.warning('[LIVE FLATTEN] Broker write blocked: %s', exc)

    def finish_flatten(self):
        self.progress = BslProgress(BslState.FLAT, 0)
        self._project_position(None)

    def submit(self, *, symbol, entry_price, timestamp, checkpoint_time, lots_override,
               base_sl_points_override, entry_decision_id, early_failure_context, on_first_fill,
               sizing_zone="B"):
        """Use the strategy's approved lot count and persist its stop plan with the BUY."""
        at = checkpoint_time
        try:
            if symbol != self.contract.symbol or not entry_decision_id:
                raise ValueError('The BUY requires a decision ID and the selected contract')
            integer(lots_override, 'approved lots', positive=True)
            # Entry needs a usable bid. Check the same cache
            # as the post-fill path before reserving a BUY in the journal.
            health = self.trader.feed_health_monitor
            bid = self.trader._live_bid.current(at, self.trader.source.connection_generation, health)
            if bid is None:
                reason = health.get_snapshot().live_bid_reason
                raise JournalError(f'Initial protection requires a current broker bid ({reason})')
            entry_price = decimal_value(entry_price, 'BUY limit', positive=True)
            risk = self.trader.config['risk']
            # The configured fallback is the only stop we can identify as fixed.
            # An explicit decision override supplies a distance without its origin.
            fixed = (base_sl_points_override is None
                     and risk.get('adaptive_stop_loss_enabled', False) is False
                     and risk.get('sl_regression_enabled', False) is False)
            arming_distance = self.arming_policy.arming_distance if fixed and self.arming_policy.mode == 'DELAYED' else None
            plan = InitialProtection(self.default_distance if base_sl_points_override is None
                                     else base_sl_points_override, self.limit_gap, arming_distance)
            trigger = round_stop_trigger(entry_price - plan.distance, self.contract.tick_size)
            adverse_exit = trigger - plan.limit_gap
            if adverse_exit <= 0:
                raise ValueError('The modeled protective sell limit must be positive')
            validate_stop_limit_gap(trigger, adverse_exit)
            request = OrderRequest(f'BUY:{entry_decision_id}', self.account_id, self.contract, Side.BUY,
                                   lots_override * self.contract.lot_size, OrderKind.LIMIT, timestamp, entry_price)
            previous_entry_time = (self.trader.strategy.entry_permission_engine.last_entry_time
                                   if self.recheck_working_buy else None)
            result = self.risk.submit_entry(
                self.placement, request, at=at, capital=self.trader._current_live_capital(),
                adverse_exit_price=adverse_exit, request_refresh=self._request_refresh,
                initial_protection=plan,
                sizing_zone=sizing_zone,
            )
        except (JournalError, ValueError) as exc:
            logger.warning('[LIVE ENTRY] decision=%s rejected=%s', entry_decision_id, exc)
            return None
        logger.info('[LIVE ENTRY] intent=%s outcome=%s order=%s quantity=%d modeled_stop_limit=%s '
                    'planned_bsl_arming=%s arming_distance=%s',
                    request.intent_id, result.outcome.value, result.order_id, request.quantity, adverse_exit,
                    'IMMEDIATE' if plan.arming_distance is None else 'DELAYED_FIXED', plan.arming_distance)
        if result.outcome in {PlacementOutcome.ACKNOWLEDGED, PlacementOutcome.SUBMISSION_UNKNOWN}:
            self.tp1_progress = self.tp2_progress = TargetHandoffState.IDLE
            self._on_first_fill = on_first_fill
            if self.recheck_working_buy:
                self._working_entry_reference = request.intent_id, previous_entry_time
        return None  # The engine projects the position only after confirmed broker executions.

    def working_entry_check(self):
        """Recheck the original decision with the same input contract as paper."""
        if not self.recheck_working_buy or self._working_entry_reference is None:
            return None
        intent_id, previous_entry_time = self._working_entry_reference
        state = self.journal.state
        entry = state['orders'].get(intent_id)
        if entry is None or entry['phase'] == 'TERMINAL' or state['flatten'] is not None:
            return None
        return WorkingEntryCheck(entry['request']['quantity'] // self.contract.lot_size, previous_entry_time)

    def _advance_working_buy(self, state, entry, at, working_entry):
        if state['flatten'] is not None:
            return
        intent_id = state['entry_claim']
        view = self.trader.broker_account_view(at)
        position = None
        partial = working_partial_buy(view, entry) if view is not None else None
        if partial is not None:
            position = self.trader.position_manager.positions.get(entry['order_id'])
        submitted_at = datetime.fromisoformat(entry['submitted_at']) if 'submitted_at' in entry else None
        deadline = submitted_at + self.buy_working_window if submitted_at is not None else None
        reason = None
        if (self._working_entry_reference is None or self._working_entry_reference[0] != intent_id
                or deadline is None):
            reason = 'Working BUY permission context unavailable'
        elif working_entry is not None and working_entry.allowed is False:
            reason = f"BUY permission withdrawn: {working_entry.reason or 'ENTRY_RULE_BLOCKED'}"
        elif self.trader.position_manager.daily_risk_status.get('paused'):
            reason = 'Daily risk halt during working BUY'
        elif at >= deadline:
            reason = 'Working BUY window elapsed'
        elif position is not None:
            mark = self.trader._live_bid.current(at, self.trader.source.connection_generation,
                                                self.trader.feed_health_monitor)
            latest_fill = max(fill.executed_at for fill in self.trader.position_manager.confirmed_executions
                              if fill.order_id == entry['order_id'] and fill.side is Side.BUY)
            distance = InitialProtection(**entry['initial_protection']).distance
            trigger = round_stop_trigger(position.confirmed_average_price - distance, self.contract.tick_size)
            if mark is not None and mark.as_of >= latest_fill and mark.bid_price <= trigger:
                reason = BSL_EXIT

        quantity = None if view is None else partial.filled_quantity if partial is not None else 0
        if reason is not None:
            # Latch the withdrawal before any cancel write. The shared broker
            # view resolves order identity, terminal state and every racing fill.
            logger.warning('[LIVE BUY WITHDRAWAL] event=requested intent=%s reason=%s filled=%s at=%s deadline=%s',
                           intent_id, reason, quantity, at.isoformat(), deadline)
            progress = BslProgress(BslState.EXIT_DUE, quantity)
        elif view is None:
            progress = BslProgress(BslState.UNVERIFIED)
        else:
            progress = BslProgress(BslState.UNPROTECTED if partial is not None else BslState.PENDING, quantity)
        self._publish(progress, at, intent_id, f'{intent_id}:initial-bsl')
        if position is not None:
            self._project_position(position)
        if reason is not None:
            self.trader._begin_flatten(reason, at=at)

    def _withdraw_expired_buy(self, state, entry, view, at):
        if (self.buy_working_window is None or entry['phase'] != 'ACKNOWLEDGED'
                or state['flatten'] is not None or 'submitted_at' not in entry):
            return
        order_id = entry['order_id']
        deadline = datetime.fromisoformat(entry['submitted_at']) + self.buy_working_window
        if (at < deadline or order_id in state['cancellations']
                or not any(row.order_id == order_id and row.filled_quantity == 0 for row in view.orders)):
            return
        # Partial fills and operator/session exits already have cancellation paths.
        self.journal.cancel_live_entry(
            self.cancellation, at=at, account_view=self.trader.broker_account_view,
            request_refresh=self._request_refresh, buy_deadline=deadline,
        )

    def _latch_direct_tp1_protection(self, state, entry, mark, at):
        direct = entry.get('direct_tp1')
        if direct is None or direct['settled_at'] is not None or state['flatten'] is not None or mark is None:
            return state
        qualified_at = datetime.fromisoformat(direct['qualified_at'])
        if mark.as_of < qualified_at or mark.as_of.astimezone(IST).date() != qualified_at.astimezone(IST).date():
            return state
        # A valid bid can latch protective intent while the account view is
        # stale. It can never certify exposure or permit a broker write.
        if mark.bid_price <= Decimal(direct['trigger']):
            self.trader._begin_flatten(BSL_EXIT, at=at)
        elif mark.bid_price <= Decimal(direct['arming_level']) and not direct['arm_due']:
            self.journal.record_direct_tp1(state['entry_claim'], 'arm_due', at)
        else:
            return state
        return self.journal.state

    def _latch_armed_target_breach(self, state, mark, at):
        """Keep a price-triggered Flatten while its SELL is awaiting broker evidence."""
        if state['flatten'] is not None or mark is None:
            return
        orders = active_trade_orders(state)
        for stop in orders.values():
            handoff = stop.get('tp1_handoff') or stop.get('tp2_handoff')
            if handoff is None:
                continue
            target = orders.get(f"{handoff['id']}/target")
            if target is None or target['phase'] == 'TERMINAL':
                continue
            request = stop['request']
            contract = request['contract']
            if (mark.symbol, mark.token, mark.exchange) != (contract['symbol'], contract['token'], contract['exchange']):
                continue
            trigger = Decimal(request['trigger_price'])
            session = datetime.fromisoformat(request['created_at']).astimezone(IST).date()
            if mark.as_of.astimezone(IST).date() == session and mark.bid_price <= trigger:
                logger.warning('[TP HANDOFF] event=breach_while_unverified handoff=%s bid=%s trigger=%s at=%s',
                               handoff['id'], mark.bid_price, trigger, at.isoformat())
                self.trader._begin_flatten(BSL_EXIT, at=at)
                return

    def request_strategy_close(self, signal, position_id, tick):
        if not self.strategy_close:
            return
        state = self.journal.state
        entry_id = state['entry_claim']
        entry = state['orders'].get(entry_id, {})
        position = self.trader.position_manager.positions.get(position_id)
        at = tick.ingest_ts
        if (self.journal.fault or entry.get('order_id') != position_id or position is None
                or 'completed_at' in entry or tick.exchange_ts is None or tick.exchange_ts < position.entry_time
                or position.entry_time.astimezone(IST).date() != at.astimezone(IST).date()):
            return
        reason = signal.reason.strip()
        if not reason:
            return
        pre_tp1_only = (signal.metadata or {}).get('pre_tp1_only') is True
        try:
            saved = self.journal.request_strategy_close(entry_id, reason=reason, at=at, pre_tp1_only=pre_tp1_only)
        except JournalError as exc:
            logger.warning('[LIVE STRATEGY CLOSE] event=blocked entry=%s reason=%s', entry_id, exc)
            return
        if saved:
            logger.info('[LIVE STRATEGY CLOSE] event=requested entry=%s reason=%s pre_tp1_only=%s at=%s',
                        entry_id, reason, pre_tp1_only, at.isoformat())

    def _advance_strategy_close(self, state, entry, view, at):
        close = entry['strategy_close']
        entry_id = state['entry_claim']
        if self.journal.fault or datetime.fromisoformat(close['at']).astimezone(IST).date() != at.astimezone(IST).date():
            return False
        if close['pre_tp1_only']:
            if view is None or view.trades is None:
                return False
            if tp1_complete(state, entry, view):
                self.journal.resolve_strategy_close(entry_id, flatten=False)
                logger.info('[LIVE STRATEGY CLOSE] event=superseded entry=%s reason=tp1_completed', entry_id)
                return False
            if any(action['phase'] != 'TERMINAL' and action['request']['reason'] == 'Take Profit 1'
                   for action in active_trade_orders(state).values()):
                return False
        self.journal.resolve_strategy_close(entry_id, flatten=True)
        logger.info('[LIVE STRATEGY CLOSE] event=flatten entry=%s reason=%s', entry_id, close['reason'])
        self.trader._begin_flatten(close['reason'], at=at)
        return True

    def observe_reduction(self, entry_id, position, executed, remaining, requested):
        if position is not None:
            position.early_failure_reduce_applied = executed > 0
            strategy = self.trader.strategy
            management = getattr(strategy, '_active_position_management', None)
            if management and management.get('position_id') == position.position_id:
                management['reduce_applied'] = executed > 0
                management['reduction_confirmed_quantity'] = executed
        key = (entry_id, executed)
        if executed and key != self._last_reduction_fill:
            logger.info('[LIVE REDUCTION] event=confirmed_fill entry=%s requested=%d executed=%d remaining=%d',
                        entry_id, requested, executed, remaining)
            self._last_reduction_fill = key

    def _strategy_flatten_due(self, state, entry, view, at, tick):
        """Evaluate trailing and CTS for the current BUY using reconciled execution facts."""
        if self.journal.fault or view is None or view.trades is None or 'completed_at' in entry:
            return False
        order_id = entry['order_id']
        position = self.trader.position_manager.positions.get(order_id)
        contract = self.contract
        quantity = next((row.net_quantity for row in view.positions
                         if (row.symbol, row.token, row.exchange, row.product)
                         == (contract.symbol, contract.token, contract.exchange, 'INTRADAY')), 0)
        if position is None or quantity <= 0 or position.current_quantity != quantity:
            return False
        risk = self.trader.config['risk']
        reason = None
        detail = None
        if (risk['use_trail_stop'] and entry['phase'] == 'TERMINAL' and tick is not None
                and tick.exchange_ts is not None):
            latest_buy = max((fill.executed_at for fill in view.trades
                              if fill.order_id == order_id and fill.side is Side.BUY), default=None)
            if latest_buy is not None and latest_buy <= tick.exchange_ts:
                price = Decimal(str(tick.price))
                trigger = Decimal(entry['trailing_trigger']) if 'trailing_trigger' in entry else None
                if trigger is not None and price <= trigger:
                    reason = ExitReason.TRAILING_STOP.value
                    detail = f'price={price} trigger={trigger}'
                else:
                    tightened = price - Decimal(str(risk['trail_distance_points']))
                    if (tightened > 0 and (trigger is None or tightened > trigger)
                            and (trigger is not None or price - position.confirmed_average_price
                                 >= Decimal(str(risk['trail_activation_points'])))):
                        self.journal.tighten_trailing_trigger(state['entry_claim'], tightened)
                        if trigger is None:
                            logger.info('[LIVE TRAILING] event=armed entry=%s trigger=%s at=%s',
                                        state['entry_claim'], tightened, at.isoformat())
        if reason is None and risk['cascading_cts_enabled']:
            reason, detail = self._cts_due(state, entry, position, view, risk, at)
        if reason is None:
            return False
        logger.info('[LIVE STRATEGY EXIT] entry=%s reason=%s quantity=%d %s at=%s',
                    state['entry_claim'], reason, quantity, detail, at.isoformat())
        self.trader._begin_flatten(reason, at=at)
        return True

    def _cts_due(self, state, entry, position, view, risk, at):
        timers = risk['cts_timers_seconds']
        if not timers:
            return None, None
        leg, started = 0, position.entry_time
        allocation = entry.get('tp1_quantity')
        tp1 = tp1_executions(state, view.trades) if allocation else ()
        if allocation and sum(fill.quantity for fill in tp1) == allocation:
            completed = max(fill.executed_at for fill in tp1)
            if timers[0] <= 0 or completed <= started + timedelta(seconds=timers[0]):
                leg, started = 1, completed
        if leg >= len(timers) or timers[leg] <= 0:
            return None, None
        deadline = started + timedelta(seconds=timers[leg])
        if at < deadline:
            return None, None
        # The clock records the due objective even when a bid cannot price the SELL.
        # Use the existing CTS severity labels when a current bid can classify the leg.
        reason = f'CTS{leg + 1}'
        mark = self.trader._live_bid.current(at, self.trader.source.connection_generation,
                                            self.trader.feed_health_monitor)
        if mark is not None and mark.as_of >= started:
            anchor = position.confirmed_average_price
            if leg == 1:
                anchor += Decimal(str(risk['tp_points'][0]))
            adverse = anchor - mark.bid_price
            if adverse >= Decimal(str(risk['cts_hard_threshold_points'])):
                reason += '-H'
            elif adverse >= Decimal(str(risk['cts_soft_threshold_points'])):
                reason += '-S'
        return reason, f'started={started.isoformat()} deadline={deadline.isoformat()}'

    def _flatten_rejected_initial_stop(self, state, at):
        if not self.automatic_flatten or self.journal.fault or state['flatten'] is not None:
            return False
        entry_id = state['entry_claim']
        entry = state['orders'].get(entry_id, {})
        stop_intent = f'{entry_id}:initial-bsl'
        stop = state['orders'].get(stop_intent)
        if (stop is None or stop['phase'] != 'TERMINAL' or stop['request']['reason'] != INITIAL_BSL
                or stop['request']['kind'] != OrderKind.STOP_LIMIT.value
                or 'triggered_order_id' in stop or 'completed_at' in entry):
            return False

        status = self.trader.broker_account_status(at)
        view = status.execution_view
        rejection = stop.get('placement_rejection')
        if rejection is None and (view is None or not any(
                order.order_id == stop['order_id'] and order.status == 'REJECTED' and order.filled_quantity == 0
                for order in view.orders)):
            return False

        # Last verified facts are suitable for the warning only. Flatten must
        # get its quantity and admission from the current shared broker view.
        observed = view or status.last_verified
        contract = self.contract
        quantity = None if observed is None else next((
            row.net_quantity for row in observed.positions
            if (row.symbol, row.token, row.exchange, row.product)
            == (contract.symbol, contract.token, contract.exchange, 'INTRADAY')
        ), 0)
        if view is not None and quantity <= 0:
            return False

        logger.warning('[LIVE INITIAL BSL] event=rejected entry=%s stop_intent=%s order=%s error_code=%s '
                       'remaining=%s broker_verified=%s action=FLATTEN',
                       entry_id, stop_intent, stop['order_id'], rejection['error_code'] if rejection else None,
                       quantity, view is not None)
        self._publish(BslProgress(BslState.EXIT_DUE, quantity if view is not None else None,
                                  Decimal(stop['request']['trigger_price'])), at, entry_id, stop_intent)
        self.trader._begin_flatten(INITIAL_BSL_REJECTED, at=at)
        if rejection is not None:
            # The placement refusal is durable. Confirm the remaining long
            # and available SELL slot with a read after the objective.
            self._request_refresh()
        return True

    def advance(self, at, *, settle_targets_only=False, working_entry=None, trailing_tick=None):
        state = self.journal.state
        intent_id = state['entry_claim']
        if intent_id is None:
            return
        entry = state['orders'][intent_id]
        if not settle_targets_only and self._flatten_rejected_initial_stop(state, at):
            return
        pending_close = self.strategy_close and 'strategy_close' in entry
        if (self.trailing_and_cts or pending_close) and state['flatten'] is None and not settle_targets_only:
            try:
                view = self.trader.broker_account_view(at)
                due = self.trailing_and_cts and self._strategy_flatten_due(state, entry, view, at, trailing_tick)
                if not due and pending_close:
                    due = self._advance_strategy_close(state, entry, view, at)
            except JournalError as exc:
                logger.error('[LIVE STRATEGY EXIT] entry=%s could not persist: %s', intent_id, exc)
                return
            if due:
                settle_targets_only = True
                state = self.journal.state
                entry = state['orders'][intent_id]
        if self.recheck_working_buy and entry['phase'] != 'TERMINAL' and not settle_targets_only:
            self._advance_working_buy(state, entry, at, working_entry)
            return
        stop_intent = f'{intent_id}:initial-bsl'
        mark = self.trader._live_bid.current(at, self.trader.source.connection_generation,
                                            self.trader.feed_health_monitor)
        try:
            state = self._latch_direct_tp1_protection(state, entry, mark, at)
            view = self.trader.broker_account_view(at)
            if view is None:
                # Market data may establish protective intent. Broker writes
                # still require the shared reconciled account view.
                self._latch_armed_target_breach(state, mark, at)
        except JournalError as exc:
            logger.warning('[LIVE PROTECTION] intent=%s protection could not be recorded: %s', intent_id, exc)
            self._publish(BslProgress(BslState.UNVERIFIED), at, intent_id, stop_intent)
            return
        entry = state['orders'][intent_id]
        direct = entry.get('direct_tp1')
        if view is None or 'initial_protection' not in entry:
            if any('tp2_handoff' in action for action in active_trade_orders(state).values()):
                self.tp2_progress = TargetHandoffState.UNVERIFIED
                self.progress = BslProgress(BslState.UNVERIFIED)
                return
            if settle_targets_only:
                return
            if direct is not None or 'tp1_handoff' in state['orders'].get(stop_intent, {}):
                self.tp1_progress = TargetHandoffState.UNVERIFIED
                self.progress = BslProgress(BslState.UNVERIFIED)
                return
            self._publish(BslProgress(BslState.UNVERIFIED), at, intent_id, stop_intent)
            return

        order_id = entry['order_id']
        position = self.trader.position_manager.positions.get(order_id)
        if (self.strategy_close and position is not None and view.trades is not None
                and tp1_complete(state, entry, view)):
            position.tp_executed = [True]
        if self.automatic_flatten and not settle_targets_only and state['flatten'] is None:
            partial = working_partial_buy(view, entry)
            cancelled_for_expiry = 'buy_deadline' in state['cancellations'].get(order_id, {})
            if partial is not None and not cancelled_for_expiry:
                logger.warning('[LIVE PARTIAL BUY] order=%s confirmed=%s requested=%s action=FLATTEN',
                               order_id, partial.filled_quantity, entry['request']['quantity'])
                self._publish(BslProgress(BslState.EXIT_DUE, partial.filled_quantity), at, intent_id, stop_intent)
                self._project_position(position)
                self.trader._begin_flatten(PARTIAL_BUY_EXIT, at=at)
                return

        if self.automatic_flatten and position is not None and state['flatten'] is None and not settle_targets_only:
            stop_ids = {action.get('triggered_order_id', action['order_id'])
                        for action in active_trade_orders(state).values()
                        if action['phase'] == 'TERMINAL' and action['request']['kind'] == OrderKind.STOP_LIMIT.value}
            if any(row.order_id in stop_ids and row.filled_quantity for row in view.orders):
                # A poll can first see the stop already terminal with a
                # partial fill. A subsequent rebound does not cancel its exit.
                self.trader._begin_flatten(BSL_EXIT, at=at)
                state = self.journal.state
        buy_times = [fill.executed_at for fill in self.trader.position_manager.confirmed_executions
                     if fill.order_id == order_id and fill.side is Side.BUY]
        plan = InitialProtection(**entry['initial_protection'])
        # Legacy BUY records and current immediate plans both omit arming_distance.
        arming_policy = (BslPolicy('IMMEDIATE', self.arming_policy.arming_distance)
                         if plan.arming_distance is None else BslPolicy('DELAYED', plan.arming_distance))
        if mark is not None and (not buy_times or mark.as_of < max(buy_times)):
            mark = None
        try:
            if 'reduction' in entry:
                if recover_legacy_reduction(self, state, entry, view, position, mark, at):
                    self._project_position(position)
                    return
                if entry['reduction']['outcome'] == 'RESTORED':
                    stop_intent = f'{intent_id}:reduce/restore'
            if self._advance_tp1(state, entry, stop_intent, view, position, mark, plan, at,
                                 arming_policy=arming_policy, settle_targets_only=settle_targets_only):
                self._project_position(position)
                return
            if settle_targets_only:
                return
            self._withdraw_expired_buy(state, entry, view, at)
            if direct is not None:
                if direct['arm_due']:
                    arming_policy = BslPolicy('IMMEDIATE', plan.arming_distance)
                # A new stop or Flatten must act on a quote at or after the
                # latest reconciled execution, including a racing TP1 fill.
                latest_fill = max((fill.executed_at for fill in self.trader.position_manager.confirmed_executions
                                   if fill.contract == self.contract), default=None)
                if mark is not None and (latest_fill is None or mark.as_of < latest_fill):
                    mark = None
            premium = mark.bid_price if mark is not None else None
            progress = advance_bsl(
                self.trader, self.placement, contract=self.contract, at=at, intent_id=stop_intent,
                observed_price=premium, effective_bsl_points=plan.distance, arming_policy=arming_policy,
                stop_limit_gap=plan.limit_gap, cancellation=self.cancellation,
                submit_initial_stop=self._submit_protective_sell if self._protective_sell_clock is not None else None,
            )
        except BrokerWriteThrottled:
            self._request_refresh()
            progress = BslProgress(BslState.UNPROTECTED, position.current_quantity if position else None)
        except JournalError as exc:
            logger.warning('[LIVE PROTECTION] intent=%s blocked=%s', intent_id, exc)
            progress = BslProgress(BslState.UNPROTECTED, position.current_quantity if position else None)
        self._publish(progress, at, intent_id, stop_intent, min(buy_times, default=None))
        self._project_position(position)
        if progress.placement is not None and progress.placement.outcome is PlacementOutcome.REJECTED:
            self._flatten_rejected_initial_stop(self.journal.state, at)

    def _target_price(self, position, index):
        points = self.trader.position_manager.tp_points
        if position is None or position.confirmed_average_price is None or index >= len(points):
            return None
        distance = decimal_value(points[index], f'TP{index + 1} points', positive=True)
        return round_stop_trigger(position.confirmed_average_price + distance, self.contract.tick_size)

    def _advance_tp1(self, state, entry, stop_intent, view, position, mark, plan, at, *,
                     arming_policy, settle_targets_only):
        orders = state['orders']
        stop = orders.get(stop_intent)
        direct = entry.get('direct_tp1')
        if stop is None and (plan.arming_distance is None or entry['phase'] != 'TERMINAL'
                             or (direct is None and (self.tp1_working_seconds is None or settle_targets_only))):
            return False

        target_price = self._target_price(position, 0)
        quantity = 0 if position is None else position.current_quantity
        planned = entry.get('tp1_quantity')
        if planned is None and target_price is not None:
            manager = self.trader.position_manager
            planned = take_profit_quantity(position, quantity, manager.tp_percentages[0],
                                           final=len(manager.tp_points) == 1)
        broker_orders = {row.order_id: row for row in view.orders}
        if stop is None:
            trigger = arming_level = None
            if position is not None:
                average = position.confirmed_average_price
                trigger = round_stop_trigger(average - plan.distance, self.contract.tick_size)
                if trigger > plan.limit_gap:
                    arming_level = arming_policy.arming_level(
                        average, trigger, adaptive=False, tp1_complete=False, tick=self.contract.tick_size,
                    )
            status = advance_direct_tp1(
                self.trader, self.placement, self.cancellation, contract=self.contract, at=at,
                state=state, view=view, position=position, mark=mark, target_price=target_price,
                allocation=planned, working_seconds=self.tp1_working_seconds, arming_level=arming_level,
                trigger=trigger, allow_new=not settle_targets_only,
            )
            if status is None:
                return False
            self.tp1_progress = status
            self._project_target(status, None, None, orders, broker_orders, quantity)
            return True

        if direct is not None and stop['request']['reason'] == TP1_RATCHET:
            armed_at = direct['ratchet_armed_at']
            if armed_at is None and broker_stop_progress(stop, broker_orders, quantity).state is BslState.ARMED:
                self.journal.record_direct_tp1(state['entry_claim'], 'ratchet_armed', at)
                armed_at = at.isoformat()
            if armed_at is not None:
                self.tp1_progress = TargetHandoffState.RESTORED
            return self._advance_tp2(
                state, stop_intent, broker_orders, position, mark, at,
                protection_end=None if armed_at is None else {'state': 'RESTORED', 'at': armed_at},
                settle_only=settle_targets_only,
            )

        root_handoff = stop.get('tp1_handoff')
        if root_handoff is None and (self.tp1_working_seconds is None or settle_targets_only):
            return False
        premium = None if mark is None else mark.bid_price
        eligible = None if premium is None or target_price is None else premium >= target_price
        if root_handoff is None and eligible is not True:
            return False

        while (handoff := stop.get('tp1_handoff')) is not None:
            restored_intent = f"{handoff['id']}/restore"
            restored = orders.get(restored_intent)
            if restored is None:
                break
            if restored['request']['reason'] == TP1_RATCHET:
                if self._advance_tp2(state, restored_intent, broker_orders, position, mark, at,
                                     protection_end=handoff.get('protection_end'), settle_only=settle_targets_only):
                    self.tp1_progress = TargetHandoffState.RESTORED
                    return True
                break
            if restored['request']['reason'] != INITIAL_BSL:
                break
            # An existing descendant owns the SELL slot even while its
            # own cancellation or replacement awaits broker evidence.
            if 'tp1_handoff' not in restored:
                end = handoff.get('protection_end')
                if (settle_targets_only or self.tp1_working_seconds is None or eligible is not True or end is None
                        or mark.as_of <= datetime.fromisoformat(end['at'])
                        or state['flatten'] is not None
                        or broker_stop_progress(restored, broker_orders, quantity).state is not BslState.ARMED):
                    break
            stop_intent, stop = restored_intent, restored

        if settle_targets_only and (not self.automatic_flatten or state['flatten'] is None or handoff is None):
            return False
        self.tp1_progress = advance_tp1(
            self.trader, self.placement, self.cancellation, contract=self.contract, at=at,
            stop_intent_id=stop_intent, handoff_id=handoff['id'] if handoff else f'{stop_intent}:tp1',
            observed_price=premium, target_eligible=eligible,
            working_seconds=handoff['working_seconds'] if handoff else self.tp1_working_seconds,
            tp1_quantity=planned, target_limit_price=target_price, ratchet_limit_gap=plan.limit_gap,
        )
        if self.tp1_progress is TargetHandoffState.IDLE and root_handoff is None:
            return False
        self._project_target(self.tp1_progress, stop, handoff, orders, broker_orders, quantity)
        return True

    def _advance_tp2(self, state, stop_intent, broker_orders, position, mark, at, *, protection_end, settle_only):
        orders = state['orders']
        stop = orders[stop_intent]
        handoff = stop.get('tp2_handoff')
        quantity = 0 if position is None else position.current_quantity
        target_price = self._target_price(position, 1)
        premium = None if mark is None else mark.bid_price
        eligible = None if premium is None or target_price is None else premium >= target_price
        flatten = state['flatten']
        settling = settle_only or self.trader._shutdown_requested or self.trader._flatten_reason is not None
        can_start = not settling and flatten is None and self.tp2_working_seconds is not None

        # Route to the last durable owner even if the bid, configuration or
        # broker view no longer supports starting a new target.
        while handoff is not None:
            restored_intent = f"{handoff['id']}/restore"
            restored = orders.get(restored_intent)
            if restored is None or restored['request']['reason'] != TP1_RATCHET:
                break
            if 'tp2_handoff' not in restored:
                end = handoff.get('protection_end')
                if (not can_start or eligible is None or end is None or end['state'] != 'RESTORED'
                        or mark.as_of <= datetime.fromisoformat(end['at'])
                        or broker_stop_progress(restored, broker_orders, quantity).state is not BslState.ARMED):
                    break
                # A new authorization needs a below-target bid after rearm
                # followed by a later qualifying bid. Reopen starts fresh.
                if not eligible:
                    self._tp2_retry_below = (restored_intent, mark.as_of)
                    break
                below = self._tp2_retry_below
                if below is None or below[0] != restored_intent or mark.as_of <= below[1]:
                    break
                protection_end = end
            stop_intent, stop = restored_intent, restored
            handoff = stop.get('tp2_handoff')

        if handoff is None and (not can_start or eligible is not True or protection_end is None
                                or protection_end['state'] != 'RESTORED'
                                or mark.as_of <= datetime.fromisoformat(protection_end['at'])):
            return False
        if settling and quantity > 0 and flatten is None:
            # Flatten must be recorded before this path can cancel a target.
            return False
        self.tp2_progress = advance_tp2(
            self.trader, self.placement, self.cancellation, contract=self.contract, at=at,
            stop_intent_id=stop_intent, handoff_id=handoff['id'] if handoff else f'{stop_intent}:tp2',
            observed_price=premium, target_eligible=eligible, target_limit_price=target_price,
            working_seconds=handoff['working_seconds'] if handoff else self.tp2_working_seconds,
        )
        if self.tp2_progress is TargetHandoffState.IDLE and handoff is None:
            return False
        self._project_target(self.tp2_progress, stop, handoff, orders, broker_orders, quantity)
        return True

    def _project_target(self, status, stop, handoff, orders, broker_orders, quantity):
        if status is TargetHandoffState.RESTORED:
            self.progress = broker_stop_progress(orders[f"{handoff['id']}/restore"], broker_orders, quantity)
        elif status is TargetHandoffState.STOP_SETTLEMENT:
            self.progress = broker_stop_progress(stop, broker_orders, quantity)
        else:
            bsl_state = {
                TargetHandoffState.FLAT: BslState.FLAT,
                TargetHandoffState.PROTECTIVE_EXIT: BslState.EXIT_DUE,
                TargetHandoffState.UNVERIFIED: BslState.UNVERIFIED,
                TargetHandoffState.RESTORE_PENDING: BslState.PENDING,
            }.get(status, BslState.UNPROTECTED)
            self.progress = BslProgress(bsl_state, quantity)

    def _project_position(self, position):
        if position is None:
            active_id = self.trader.active_position_id
            if active_id is not None:
                if self.progress.state is not BslState.FLAT:
                    return
                self.trader.strategy.on_position_closed(active_id, 'Broker confirmed flat')
            self.trader.active_position_id = None
            self._last_entry_quantity = None
            return
        first_fill = self.trader.active_position_id != position.position_id
        self.trader.active_position_id = position.position_id
        try:
            if first_fill and self._on_first_fill is not None:
                callback, self._on_first_fill = self._on_first_fill, None
                callback(position.position_id)
                self.trader.enqueue_executed_entry_telemetry(position.position_id, position.current_quantity)
            elif (not first_fill and position.initial_quantity != self._last_entry_quantity
                  and getattr(self.trader.strategy, 'position_id', None) == position.position_id):
                self.trader.strategy.update_confirmed_entry(position)
        except Exception as exc:
            logger.error('[LIVE ENTRY] confirmed position callback failed order=%s error=%s',
                         position.position_id, type(exc).__name__)
        self._last_entry_quantity = position.initial_quantity

    def _publish(self, progress, at, intent_id, stop_intent, first_fill=None):
        self.progress = progress
        key = (progress.state, progress.quantity, progress.trigger)
        if key == self._logged:
            return
        self._logged = key
        action = self.journal.state['orders'].get(stop_intent, {})
        sent_at = datetime.fromisoformat(action['submitted_at']) if 'submitted_at' in action else None
        armed_at = at if progress.state is BslState.ARMED else None
        fill_to_send = (sent_at - first_fill).total_seconds() * 1000 if sent_at and first_fill else None
        send_to_armed = (armed_at - sent_at).total_seconds() * 1000 if armed_at and sent_at else None
        fill_to_armed = (armed_at - first_fill).total_seconds() * 1000 if armed_at and first_fill else None
        logger.info('[LIVE INITIAL BSL] intent=%s stop_intent=%s order=%s state=%s quantity=%s '
                    'trigger=%s observed_at=%s fill_to_send_ms=%s send_to_armed_ms=%s fill_to_armed_ms=%s',
                    intent_id, stop_intent, action.get('order_id'), progress.state.value, progress.quantity,
                    progress.trigger, at.isoformat(), fill_to_send, send_to_armed, fill_to_armed)
