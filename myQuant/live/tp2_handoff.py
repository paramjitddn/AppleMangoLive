"""Offline transfer from a broker-held stop to a take-profit exit."""
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
import logging

from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import (
    BSL_EXIT, INITIAL_BSL, TP1_RATCHET, BslState, broker_stop_progress,
    round_stop_trigger, tp1_handoff_order_ids, tp1_stop_level,
)
from myQuant.live.execution_contract import OrderKind, OrderRequest, Side, decimal_value

logger = logging.getLogger(__name__)


class TargetHandoffState(str, Enum):
    IDLE = 'IDLE'
    UNVERIFIED = 'UNVERIFIED'
    STOP_SETTLEMENT = 'STOP_SETTLEMENT'
    TARGET_WORKING = 'TARGET_WORKING'
    TARGET_SETTLEMENT = 'TARGET_SETTLEMENT'
    RESTORE_PENDING = 'RESTORE_PENDING'
    RESTORED = 'RESTORED'
    PROTECTIVE_EXIT = 'PROTECTIVE_EXIT'
    UNPROTECTED = 'UNPROTECTED'
    FLAT = 'FLAT'


Tp2State = TargetHandoffState


def _limit(value, contract):
    try:
        price = decimal_value(value, 'SELL limit', positive=True)
    except ValueError:
        return None
    return price if price % contract.tick_size == 0 else None


def advance_tp2(
    trader, placement, cancellation, *, contract, at, stop_intent_id, handoff_id, observed_price,
    target_eligible, working_seconds, target_limit_price=None, exit_limit_price=None,
) -> Tp2State:
    """Hand off the working TP1 ratchet to a full TP2 exit."""
    return _advance_target(
        trader, placement, cancellation, target_number=2, contract=contract, at=at,
        stop_intent_id=stop_intent_id, handoff_id=handoff_id, observed_price=observed_price,
        target_eligible=target_eligible, working_seconds=working_seconds,
        target_limit_price=target_limit_price, exit_limit_price=exit_limit_price,
    )


def advance_tp1(
    trader, placement, cancellation, *, contract, at, stop_intent_id, handoff_id, observed_price,
    target_eligible, working_seconds, tp1_quantity=None, target_limit_price=None,
    ratchet_limit_price=None, exit_limit_price=None,
) -> TargetHandoffState:
    """Hand off an armed initial BSL, then restore or ratchet the remainder."""
    return _advance_target(
        trader, placement, cancellation, target_number=1, contract=contract, at=at,
        stop_intent_id=stop_intent_id, handoff_id=handoff_id, observed_price=observed_price,
        target_eligible=target_eligible, working_seconds=working_seconds, tp1_quantity=tp1_quantity,
        target_limit_price=target_limit_price, ratchet_limit_price=ratchet_limit_price,
        exit_limit_price=exit_limit_price,
    )


def _advance_target(
    trader, placement, cancellation, *, target_number, contract, at, stop_intent_id, handoff_id,
    observed_price, target_eligible, working_seconds, target_limit_price, exit_limit_price,
    tp1_quantity=None, ratchet_limit_price=None,
) -> TargetHandoffState:
    """target_eligible is True for an authorized target, False when it has
    faded, and None when a fresh decision is unavailable.
    """
    quantity = None
    planned = confirmed = owed = None

    def progress(status):
        key = (target_number, handoff_id, status, planned, confirmed)
        if status is not TargetHandoffState.IDLE and getattr(trader, '_last_target_handoff_state', None) != key:
            trader._last_target_handoff_state = key
            level = (logging.WARNING if status in (TargetHandoffState.UNPROTECTED, TargetHandoffState.PROTECTIVE_EXIT)
                     else logging.INFO)
            logger.log(level, '[TP%d HANDOFF] event=status handoff=%s stop_intent=%s state=%s quantity=%s '
                       'planned=%s confirmed=%s owed=%s at=%s',
                       target_number, handoff_id, stop_intent_id, status.value, quantity,
                       planned, confirmed, owed, at.isoformat())
        return status

    journal = trader.intent_journal
    view = trader.broker_account_view(at)
    state = journal.state
    if (state['run_profile'] != 'STREAM_LIVE' or view is None or journal.fault
            or view.account_id != state['account_id'] or view.as_of > at
            or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()):
        return progress(TargetHandoffState.UNVERIFIED)
    orders = state['orders']
    stop = orders.get(stop_intent_id)
    if stop is None or stop['request']['kind'] != OrderKind.STOP_LIMIT.value:
        return progress(TargetHandoffState.IDLE)
    parent = stop['request']
    stop_reason = INITIAL_BSL if target_number == 1 else TP1_RATCHET
    if parent['reason'] != stop_reason:
        return progress(TargetHandoffState.IDLE)
    if (parent['contract']['symbol'], parent['contract']['token'], parent['contract']['exchange']) != (
        contract.symbol, contract.token, contract.exchange,
    ):
        return progress(TargetHandoffState.UNVERIFIED)
    if datetime.fromisoformat(parent['created_at']).astimezone(IST).date() != at.astimezone(IST).date():
        return progress(TargetHandoffState.UNVERIFIED)
    handoff_key = f'tp{target_number}_handoff'
    handoff = stop.get(handoff_key)
    if handoff is not None and handoff['id'] != handoff_id:
        return progress(TargetHandoffState.UNVERIFIED)
    quantity = next((position.net_quantity for position in view.positions
                     if (position.symbol, position.token, position.exchange, position.product)
                     == (contract.symbol, contract.token, contract.exchange, parent['product'])), 0)
    entry = orders.get(state['entry_claim'])
    verified_tp1 = True
    if target_number == 1:
        if entry is None or entry['phase'] != 'TERMINAL':
            return progress(TargetHandoffState.UNVERIFIED)
        planned = entry.get('tp1_quantity', tp1_quantity)
        if (type(planned) is not int or planned <= 0 or planned % contract.lot_size
                or (handoff is None and tp1_quantity is not None and planned != tp1_quantity)
                or ('tp1_quantity' not in entry and planned > quantity)):
            return progress(TargetHandoffState.UNVERIFIED)
        tp1_ids = tp1_handoff_order_ids(state)
        confirmed = sum(fill.quantity for fill in trader.position_manager.confirmed_executions
                        if fill.side is Side.SELL and fill.order_id in tp1_ids)
        owed = max(0, planned - confirmed)
        verified_tp1 = (view.trades is not None and confirmed <= planned
                        and confirmed == sum(fill.quantity for fill in view.trades
                                             if fill.side is Side.SELL and fill.order_id in tp1_ids))
    if quantity == 0:
        return progress(TargetHandoffState.FLAT if not journal.blockers() and not view.completion_blockers() else TargetHandoffState.UNVERIFIED)
    if quantity < 0:
        return progress(TargetHandoffState.UNVERIFIED)
    broker_orders = {order.order_id: order for order in view.orders}
    stop_progress = broker_stop_progress(stop, broker_orders, quantity)
    trigger = Decimal(parent['trigger_price'])
    premium = (None if observed_price is None
               else decimal_value(observed_price, 'observed option premium', positive=True))
    target_price = _limit(target_limit_price, contract)
    if handoff is None:
        if (owed == 0 or target_eligible is not True or target_price is None or premium is None or premium <= trigger
                or state['flatten'] is not None or stop_progress.state is not BslState.ARMED):
            return progress(TargetHandoffState.IDLE)
        if (not verified_tp1 or view.trade_reconciliation_blocker()
                or any(intent != stop_intent_id and action['phase'] != 'TERMINAL'
                       for intent, action in orders.items())
                or any(not action['resolved'] for action in state['cancellations'].values())
                or any(not order.terminal and order.order_id != stop['order_id'] for order in view.orders)):
            return progress(TargetHandoffState.UNVERIFIED)
        journal.begin_target_handoff(
            stop_intent_id, handoff_id, at, working_seconds, target=target_number, tp1_quantity=planned,
        )
        handoff = journal.state['orders'][stop_intent_id][handoff_key]

    target_id, restore_id, protect_id = (f'{handoff_id}/{leg}' for leg in ('target', 'restore', 'protect'))
    target, restore, protect = (orders.get(key) for key in (target_id, restore_id, protect_id))
    if restore is not None:
        protection = broker_stop_progress(restore, broker_orders, quantity)
        if protection.state is BslState.TRIGGERED:
            trader._begin_flatten(BSL_EXIT)
            return progress(TargetHandoffState.PROTECTIVE_EXIT)
        if protection.state is BslState.ARMED and not view.trade_reconciliation_blocker():
            return progress(TargetHandoffState.RESTORED)
        if restore['phase'] == 'TERMINAL':
            return progress(TargetHandoffState.UNPROTECTED)
        return progress(TargetHandoffState.RESTORE_PENDING)
    if protect is not None:
        return progress(TargetHandoffState.PROTECTIVE_EXIT)

    decision = handoff['decision']
    stop_row = broker_orders.get(stop.get('triggered_order_id', stop['order_id']))
    stop_triggered = (stop_progress.state is BslState.TRIGGERED or 'triggered_order_id' in stop
                      or (stop_row is not None and (stop_row.filled_quantity or 0) > 0))
    if decision != 'PROTECT' and (stop_triggered or state['flatten'] is not None
                                 or (premium is not None and premium <= trigger)):
        decision = 'PROTECT'
        reason = 'stop triggered' if stop_triggered else 'flatten requested' if state['flatten'] else 'stop breached'
        journal.update_target_handoff(stop_intent_id, target=target_number, decision=decision, reason=reason)
        trader._begin_flatten(BSL_EXIT)
    elif decision == 'PROTECT':
        trader._begin_flatten(BSL_EXIT)

    if stop['phase'] != 'TERMINAL':
        if (decision == 'TARGET' and stop_progress.state is BslState.ARMED
                and target_eligible is True and target_price is not None and premium is not None):
            _cancel(trader, cancellation, stop_intent_id, at, target_number)
        return progress(TargetHandoffState.PROTECTIVE_EXIT if decision == 'PROTECT' else TargetHandoffState.STOP_SETTLEMENT)

    deadline = handoff['deadline']
    expired = deadline is not None and at >= datetime.fromisoformat(deadline)
    if decision == 'TARGET' and (expired or target_eligible is False
                                 or (target is not None and target['phase'] == 'TERMINAL')):
        decision = 'RESTORE'
        reason = 'target deadline elapsed' if expired else 'target faded' if target_eligible is False else 'target settled'
        journal.update_target_handoff(stop_intent_id, target=target_number, decision=decision, reason=reason)
    if target is not None and target['phase'] != 'TERMINAL':
        if decision != 'TARGET':
            _cancel(trader, cancellation, target_id, at, target_number)
            return progress(TargetHandoffState.TARGET_SETTLEMENT)
        return progress(TargetHandoffState.TARGET_WORKING)

    if (premium is None or not verified_tp1 or view.trade_reconciliation_blocker() or journal.blockers()
            or any(not order.terminal for order in view.orders)):
        return progress(TargetHandoffState.UNPROTECTED)
    if decision == 'TARGET':
        if target_eligible is not True or target_price is None:
            decision = 'RESTORE'
            journal.update_target_handoff(
                stop_intent_id, target=target_number, decision=decision, reason='target or limit unavailable',
            )
        else:
            if deadline is None:
                journal.update_target_handoff(
                    stop_intent_id, target=target_number, deadline=at + timedelta(seconds=handoff['working_seconds']),
                    reason='target dispatch authorized',
                )
            sell_quantity = quantity if owed is None else min(owed, quantity)
            result = _send(trader, placement, target_id, contract, at, sell_quantity, target_price,
                           f'Take Profit {target_number}', target_number)
            if result.outcome in (PlacementOutcome.REJECTED, PlacementOutcome.NOT_SENT):
                journal.update_target_handoff(
                    stop_intent_id, target=target_number, decision='RESTORE', reason=result.outcome.value,
                )
                return progress(TargetHandoffState.UNPROTECTED)
            return progress(TargetHandoffState.TARGET_WORKING)

    restore_limit = Decimal(parent['limit_price'])
    restore_reason = parent['reason']
    if owed == 0 and decision != 'PROTECT':
        risk = trader.config['risk']
        if not risk['asl_ratchet_enabled']:
            return progress(TargetHandoffState.UNPROTECTED)
        position = trader.position_manager.positions.get(entry['order_id'])
        if position is None or position.current_quantity != quantity:
            return progress(TargetHandoffState.UNVERIFIED)
        reduction = decimal_value(risk['asl_tp1_risk_reduction_pct'], 'TP1 risk reduction')
        trigger = round_stop_trigger(tp1_stop_level(position.confirmed_average_price, trigger, reduction),
                                     contract.tick_size)
        restore_limit = _limit(ratchet_limit_price, contract)
        restore_reason = TP1_RATCHET
        if premium <= trigger:
            decision = 'PROTECT'
            journal.update_target_handoff(
                stop_intent_id, target=target_number, decision=decision, reason='TP1 ratchet already breached',
            )
            trader._begin_flatten(BSL_EXIT)
    if decision == 'PROTECT':
        price = _limit(exit_limit_price, contract)
        if price is not None:
            _send(trader, placement, protect_id, contract, at, quantity, price, BSL_EXIT, target_number)
        return progress(TargetHandoffState.PROTECTIVE_EXIT)

    if restore_limit is None:
        return progress(TargetHandoffState.UNPROTECTED)
    result = _send(trader, placement, restore_id, contract, at, quantity, restore_limit,
                   restore_reason, target_number, trigger=trigger)
    if result.outcome in (PlacementOutcome.REJECTED, PlacementOutcome.NOT_SENT):
        return progress(TargetHandoffState.UNPROTECTED)
    return progress(TargetHandoffState.RESTORE_PENDING)


def _cancel(trader, cancellation, intent_id, at, target_number):
    return trader.intent_journal.cancel_live_target_order(
        cancellation, intent_id, target=target_number, at=at, account_view=trader.broker_account_view,
        request_refresh=lambda: trader.source.request_account_refresh(force=True),
    )


def _send(trader, placement, intent_id, contract, at, quantity, limit, reason, target_number, *, trigger=None):
    journal = trader.intent_journal
    request = OrderRequest(
        intent_id, journal.state['account_id'], contract, Side.SELL, quantity,
        OrderKind.LIMIT if trigger is None else OrderKind.STOP_LIMIT, at, limit,
        trigger_price=trigger, reason=reason,
    )
    submit = journal.submit_live_exit if trigger is None else journal.submit_live_protection
    logger.info('[TP%d HANDOFF] event=placement_request intent=%s reason=%s quantity=%d limit=%s trigger=%s at=%s',
                target_number, intent_id, reason, quantity, limit, trigger, at.isoformat())
    result = submit(placement, request, at=at, account_view=trader.broker_account_view,
                    request_refresh=lambda: trader.source.request_account_refresh(force=True))
    logger.info('[TP%d HANDOFF] event=placement_result intent=%s outcome=%s order=%s error_code=%s',
                target_number, intent_id, result.outcome.value, result.order_id, result.error_code)
    return result
