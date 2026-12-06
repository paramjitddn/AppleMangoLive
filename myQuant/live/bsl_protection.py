"""Offline protection policy and dispatch for an already journaled long."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from enum import Enum
import logging

from myQuant.live.angel_limit_placement import PlacementOutcome, PlacementResult
from myQuant.live.execution_contract import (
    OrderKind, OrderRequest, Side, decimal_value, direct_tp1_target_intent, integer,
)

from myQuant.live.execution_journal import active_trade_orders, order_entry_intent

logger = logging.getLogger(__name__)
BSL_EXIT = 'BSL threshold breached'
INITIAL_BSL = 'Base stop protection'
INITIAL_BSL_REJECTED = 'Initial BSL rejected'
TP1_RATCHET = 'TP1 ratchet protection'


def tp1_stop_level(entry, current, reduction_percent):
    """Tighten the stop by the configured fraction of the risk to entry."""
    return max(current, current + (entry - current) * (reduction_percent / 100))


class BslState(str, Enum):
    FLAT = 'FLAT'
    UNVERIFIED = 'UNVERIFIED'
    UNARMED = 'UNARMED'
    PENDING = 'PENDING'
    ARMED = 'ARMED'
    TRIGGERED = 'TRIGGERED'
    UNPROTECTED = 'UNPROTECTED'
    EXIT_DUE = 'EXIT_DUE'


@dataclass(frozen=True)
class BslProgress:
    state: BslState
    quantity: int | None = None
    trigger: Decimal | None = None
    placement: PlacementResult | None = None


@dataclass(frozen=True)
class BslPolicy:
    mode: str
    arming_distance: Decimal

    @classmethod
    def from_risk(cls, risk):
        mode = risk.get('bsl_arming_mode', 'IMMEDIATE')
        if mode not in ('IMMEDIATE', 'DELAYED'):
            raise ValueError('bsl_arming_mode must be IMMEDIATE or DELAYED')
        distance = decimal_value(risk.get('bsl_arming_distance_points', 6), 'bsl_arming_distance_points',
                                 positive=True)
        return cls(mode, distance)

    def arming_level(self, average, trigger, *, adaptive, tp1_complete, tick):
        if self.mode == 'IMMEDIATE' or adaptive or tp1_complete:
            return None
        level = round_stop_trigger(average - self.arming_distance, tick)
        return level if level > trigger else None


def round_stop_trigger(price, tick):
    return (price / tick).to_integral_value(rounding=ROUND_CEILING) * tick


def tp1_handoff_order_ids(state, entry_id=None):
    entry_id = state['entry_claim'] if entry_id is None else entry_id
    orders = {intent: action for intent, action in state['orders'].items()
              if order_entry_intent(state, intent, action) == entry_id}
    targets = {f"{action['tp1_handoff']['id']}/target" for action in orders.values() if 'tp1_handoff' in action}
    direct = orders.get(entry_id, {}).get('direct_tp1')
    if direct is not None:
        targets.update(direct_tp1_target_intent(entry_id, attempt) for attempt in range(1, direct['attempt'] + 1))
    return {
        action['order_id'] for intent, action in orders.items()
        if intent in targets and action['request']['reason'] == 'Take Profit 1' and action['order_id'] is not None
    }


def tp1_executions(state, executions):
    order_ids = tp1_handoff_order_ids(state)
    return tuple(fill for fill in executions if fill.side is Side.SELL and fill.order_id in order_ids)


def tp1_complete(state, entry, view):
    allocation = entry.get('tp1_quantity')
    return bool(allocation and sum(fill.quantity for fill in tp1_executions(state, view.trades)) == allocation)


def broker_stop_progress(action, orders, quantity):
    """Only an exact broker row with full coverage can show an armed stop."""
    request = action['request']
    trigger = Decimal(request['trigger_price'])
    child_id = action.get('triggered_order_id')
    order = orders.get(child_id or action['order_id'])
    if order is None:
        return BslProgress(BslState.PENDING, quantity, trigger)
    contract = request['contract']
    if (order.symbol, order.token, order.exchange, order.product, order.side) != (
        contract['symbol'], contract['token'], contract['exchange'], request['product'], 'SELL',
    ):
        return BslProgress(BslState.UNVERIFIED, quantity, trigger)
    if child_id or order.status in {'TRIGGERED', 'OPEN', 'COMPLETE', 'COMPLETED'}:
        return BslProgress(BslState.TRIGGERED, quantity, trigger)
    if order.status == 'REJECTED':
        return BslProgress(BslState.UNPROTECTED, quantity, trigger)
    if (order.status == 'TRIGGER PENDING'
            and (order.kind, order.variety, order.quantity, order.filled_quantity, order.trigger_price, order.limit_price)
            == ('STOPLOSS_LIMIT', 'STOPLOSS', quantity, 0, trigger, Decimal(request['limit_price']))):
        return BslProgress(BslState.ARMED, quantity, trigger)
    return BslProgress(BslState.PENDING, quantity, trigger)


def advance_bsl(
    trader, placement, *, contract, at, intent_id, observed_price, effective_bsl_points, adaptive_bsl=False,
    tp1_quantity=0, current_stop=None, stop_limit_price=None, exit_limit_price=None, cancellation=None,
    submit_initial_stop=None, arming_policy=None, stop_limit_gap=None,
):
    """Advance one protection decision with a trusted premium and supplied limit prices.

    The caller owns the entry decision inputs and invokes this after processing
    the accepted broker snapshot. Production does not call this offline entry point.
    """
    journal = trader.intent_journal
    view = trader.broker_account_view(at)
    state = journal.state
    if state['run_profile'] != 'STREAM_LIVE' or view is None or view.account_id != state['account_id']:
        return BslProgress(BslState.UNVERIFIED)
    entry = state['orders'].get(state['entry_claim'])
    if entry is None or (entry['request']['contract']['symbol'], entry['request']['contract']['token']) != (
        contract.symbol, contract.token,
    ):
        return BslProgress(BslState.UNVERIFIED)
    exposure = next((
        position.net_quantity for position in view.positions
        if (position.symbol, position.token, position.exchange, position.product)
        == (contract.symbol, contract.token, contract.exchange, 'INTRADAY')
    ), 0)
    orders = {order.order_id: order for order in view.orders}
    trade_actions = active_trade_orders(state).values()
    pending = [action for action in trade_actions if action['phase'] != 'TERMINAL']
    stop = next((action for action in pending if action['request']['kind'] == OrderKind.STOP_LIMIT.value), None)
    if stop is not None:
        progress = broker_stop_progress(stop, orders, exposure)
        if progress.state is BslState.TRIGGERED and exposure > 0 and state['flatten'] is None:
            trader._begin_flatten(BSL_EXIT, at=at)
            logger.warning('BSL triggered with %d units still long', exposure)
        return progress
    buy_pending = entry['phase'] != 'TERMINAL'
    if exposure == 0:
        settled = not pending and not view.completion_blockers()
        return BslProgress(BslState.FLAT if settled else BslState.PENDING, 0)
    if buy_pending and exposure > 0 and cancellation is not None:
        journal.cancel_live_entry(
            cancellation, at=at, account_view=trader.broker_account_view,
            request_refresh=lambda: trader.source.request_account_refresh(force=True),
        )
    if exposure < 0 or observed_price is None:
        return BslProgress(BslState.UNVERIFIED, exposure)
    position = trader.position_manager.positions.get(entry['order_id'])
    if position is None or position.current_quantity != exposure:
        return BslProgress(BslState.UNVERIFIED, exposure)

    risk = trader.config['risk']
    if not risk['base_sl_enabled']:
        return BslProgress(BslState.UNARMED, exposure)
    integer(tp1_quantity, 'TP1 quantity')
    if 'tp1_quantity' in entry:
        tp1_quantity = entry['tp1_quantity']
        tp1_orders = tp1_handoff_order_ids(state)
    else:
        tp1_orders = {
            action['order_id'] for action in trade_actions
            if action['request']['side'] == 'SELL' and action['request']['reason'] == 'Take Profit 1'
        }
    tp1_filled = sum(fill.quantity for fill in trader.position_manager.confirmed_executions
                     if fill.side is Side.SELL and fill.order_id in tp1_orders)
    tp1_complete = tp1_quantity > 0 and tp1_filled >= tp1_quantity
    if tp1_complete and not risk['asl_ratchet_enabled']:
        return BslProgress(BslState.UNARMED, exposure)
    average = position.confirmed_average_price
    distance = decimal_value(effective_bsl_points, 'effective BSL points', positive=True)
    trigger = average - distance
    if current_stop is not None:
        trigger = max(trigger, decimal_value(current_stop, 'current stop', positive=True))
    if tp1_complete:
        factor = decimal_value(risk['asl_tp1_risk_reduction_pct'], 'TP1 risk reduction')
        trigger = tp1_stop_level(average, trigger, factor)
    trigger = round_stop_trigger(trigger, contract.tick_size)
    if trigger <= 0:
        return BslProgress(BslState.UNPROTECTED, exposure)
    premium = decimal_value(observed_price, 'observed option premium', positive=True)
    flatten = state['flatten']
    exit_due = premium <= trigger or (flatten is not None and flatten['reason'] == BSL_EXIT)
    if exit_due and flatten is None:
        trader._begin_flatten(BSL_EXIT, at=at)
        logger.warning('BSL exit due with %d units still long', exposure)
    if buy_pending:
        return BslProgress(BslState.EXIT_DUE if exit_due else BslState.UNPROTECTED, exposure, trigger)
    if pending or any(not order.terminal for order in view.orders):
        return BslProgress(BslState.EXIT_DUE if exit_due else BslState.PENDING, exposure, trigger)
    if flatten is not None and not exit_due:
        return BslProgress(BslState.UNPROTECTED, exposure, trigger)
    policy = arming_policy if arming_policy is not None else BslPolicy.from_risk(risk)
    arming_level = policy.arming_level(
        average, trigger, adaptive=adaptive_bsl, tp1_complete=tp1_complete, tick=contract.tick_size,
    )
    if not exit_due and arming_level is not None and premium > arming_level:
        return BslProgress(BslState.UNARMED, exposure, trigger)

    limit = exit_limit_price if exit_due else stop_limit_price
    if not exit_due and limit is None and stop_limit_gap is not None and trigger > stop_limit_gap:
        limit = trigger - stop_limit_gap
    if limit is None:
        return BslProgress(BslState.EXIT_DUE if exit_due else BslState.UNPROTECTED, exposure, trigger)
    if intent_id in state['orders']:
        # A terminal rejection remains visible until a new decision is supplied.
        return BslProgress(BslState.EXIT_DUE if exit_due else BslState.UNPROTECTED, exposure, trigger)
    request = OrderRequest(
        intent_id, view.account_id, contract, Side.SELL,
        exposure, OrderKind.LIMIT if exit_due else OrderKind.STOP_LIMIT, at, limit,
        trigger_price=None if exit_due else trigger,
        reason=BSL_EXIT if exit_due else (TP1_RATCHET if tp1_complete else INITIAL_BSL),
    )
    if request.reason == INITIAL_BSL and submit_initial_stop is not None:
        submit_initial_stop(request, at)
        return BslProgress(BslState.PENDING, exposure, trigger)
    submit = journal.submit_live_exit if exit_due else journal.submit_live_protection
    result = submit(placement, request, at=at, account_view=trader.broker_account_view,
                    request_refresh=lambda: trader.source.request_account_refresh(force=True))
    if result.outcome in {PlacementOutcome.REJECTED, PlacementOutcome.NOT_SENT}:
        logger.warning('BSL sell attempt %s with %d units still long', result.outcome.value, exposure)
        return BslProgress(BslState.EXIT_DUE if exit_due else BslState.UNPROTECTED, exposure, trigger, result)
    return BslProgress(BslState.PENDING, exposure, trigger, result)
