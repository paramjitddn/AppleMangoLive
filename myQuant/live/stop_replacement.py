"""Offline fallback to one replacement after a protective LIMIT settles."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import logging

from myQuant.live.angel_buy_cancellation import CancellationOutcome
from myQuant.live.angel_limit_placement import PlacementOutcome, PlacementResult
from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT
from myQuant.live.execution_contract import OrderKind, OrderRequest, Side, aware
from myQuant.live.execution_journal import BrokerWriteThrottled, JournalError, is_protective_amendment_intent
from myQuant.live.stop_repricing import BrokerSellQuote, executable_sell_bid

logger = logging.getLogger(__name__)


class ReplaceStatus(str, Enum):
    IDLE = 'IDLE'
    WAIT_CANCEL = 'WAIT_CANCEL'
    WAIT_REPLACEMENT = 'WAIT_REPLACEMENT'
    BLOCKED = 'BLOCKED'
    THROTTLED = 'THROTTLED'
    FLAT = 'FLAT'


@dataclass(frozen=True)
class ReplaceProgress:
    status: ReplaceStatus
    quantity: int | None
    reason: str = ''
    result: PlacementResult | None = None


def advance_protective_replacement(
    trader, placement, cancellation, *, intent_id, replacement_intent_id, contract, at,
    quote: BrokerSellQuote | None, max_quote_age_seconds: float, modification_unavailable=False,
) -> ReplaceProgress:
    """Advance a persisted replacement with a verified quote and broker snapshot.

    The caller verifies that modification is unavailable for the exact
    working order. A generic broker rejection alone is insufficient.
    """
    aware(at)
    journal = trader.intent_journal
    state = journal.state
    orders = state['orders']
    action = orders.get(intent_id)
    quantity = old_order_id = new_order_id = None

    def progress(status, reason='', result=None):
        key = (intent_id, status, reason, old_order_id, new_order_id, quantity)
        if status is not ReplaceStatus.IDLE and getattr(trader, '_last_stop_replace_state', None) != key:
            trader._last_stop_replace_state = key
            level = logging.WARNING if status in (ReplaceStatus.BLOCKED, ReplaceStatus.THROTTLED) else logging.INFO
            logger.log(level, '[BSL REPLACE] event=status old_order=%s new_order=%s replacement_intent=%s '
                       'state=%s remaining=%s reason=%s', old_order_id, new_order_id,
                       replacement_intent_id, status.value, quantity, reason)
        return ReplaceProgress(status, quantity, reason, result)

    if (state['run_profile'] != 'STREAM_LIVE' or action is None
            or not is_protective_amendment_intent(state, intent_id, action)):
        return progress(ReplaceStatus.IDLE)
    plan = action.get('replacement')
    if plan is None and (state['flatten'] is None or modification_unavailable is not True):
        return progress(ReplaceStatus.IDLE)
    old_order_id = action.get('triggered_order_id', action['order_id'])
    if plan is not None and plan['intent_id'] != replacement_intent_id:
        return progress(ReplaceStatus.BLOCKED, 'Replacement intent differs from the durable plan')
    replacement = orders.get(replacement_intent_id) if plan is not None else None
    if replacement is not None:
        new_order_id = replacement['order_id']

    view = trader.broker_account_view(at)
    if (view is None or journal.fault or view.account_id != state['account_id'] or view.as_of > at
            or view.as_of.astimezone(IST).date() != at.astimezone(IST).date()):
        return progress(ReplaceStatus.BLOCKED, 'Current broker account view unavailable')
    recorded = action['request']['contract']
    identity = (contract.symbol, contract.token, contract.exchange)
    if identity != (recorded['symbol'], recorded['token'], recorded['exchange']):
        return progress(ReplaceStatus.BLOCKED, 'Contract differs from the journaled protective SELL')
    quantity = next((row.net_quantity for row in view.positions
                     if (row.symbol, row.token, row.exchange, row.product)
                     == (*identity, action['request']['product'])), 0)
    if quantity == 0:
        if not view.completion_blockers() and not journal.blockers():
            return progress(ReplaceStatus.FLAT)
        return progress(ReplaceStatus.BLOCKED, 'Broker has not confirmed flat and settled')
    if quantity < 0:
        return progress(ReplaceStatus.BLOCKED, 'Broker does not show a long position')
    if state['flatten'] is None:
        return progress(ReplaceStatus.BLOCKED, 'Protective flatten objective unavailable')

    if replacement is not None:
        if replacement['phase'] == 'TERMINAL':
            return progress(ReplaceStatus.BLOCKED, 'Replacement attempt settled with exposure remaining')
        return progress(ReplaceStatus.WAIT_REPLACEMENT, 'Replacement still working or unresolved')
    if plan is None:
        attempts = action.get('amendments')
        if not attempts or attempts[-1]['phase'] != 'REJECTED':
            return progress(ReplaceStatus.BLOCKED, 'Previous amendment has no confirmed rejection')

    old_cancellation = state['cancellations'].get(old_order_id)
    if action['phase'] != 'TERMINAL' and old_cancellation is not None:
        if old_cancellation.get('outcome') == CancellationOutcome.REJECTED.value:
            return progress(ReplaceStatus.BLOCKED, 'Cancellation was rejected and the old SELL still owns the slot')
        return progress(ReplaceStatus.WAIT_CANCEL, 'Waiting for broker cancellation and fills')
    if action['phase'] == 'TERMINAL':
        if plan is None or plan['settled_at'] is None or journal.blockers() or any(not row.terminal for row in view.orders):
            return progress(ReplaceStatus.BLOCKED, 'Previous protective order is not settled for replacement')
        available_since = datetime.fromisoformat(plan['settled_at'])
    else:
        available_since = None

    try:
        bid, floor, age = executable_sell_bid(quote, at=at, max_quote_age_seconds=max_quote_age_seconds,
                                              identity=identity, available_since=available_since)
        if bid % contract.tick_size:
            raise ValueError('Replacement bid is off the contract tick grid')
    except ValueError as exc:
        return progress(ReplaceStatus.BLOCKED, str(exc))

    refresh = lambda: trader.source.request_account_refresh(force=True)
    try:
        if action['phase'] != 'TERMINAL':
            broker_order = next((order for order in view.orders if order.order_id == old_order_id), None)
            if (broker_order is None or broker_order.terminal or broker_order.limit_price is None
                    or broker_order.filled_quantity is None or broker_order.quantity is None
                    or broker_order.quantity - broker_order.filled_quantity != quantity):
                return progress(ReplaceStatus.BLOCKED, 'Protective order does not cover the current broker long')
            if bid >= broker_order.limit_price:
                return progress(ReplaceStatus.IDLE, 'Current protective LIMIT already reaches the best bid')
            if plan is None:
                journal.begin_protective_replacement(intent_id, replacement_intent_id, view, at=at)
            journal.cancel_live_protective_replacement(
                cancellation, intent_id, at=at,
                account_view=trader.broker_account_view, request_refresh=refresh,
            )
            return progress(ReplaceStatus.WAIT_CANCEL, 'Waiting for broker cancellation and fills')

        reason = action['request']['reason'] if action['request']['kind'] == OrderKind.LIMIT.value else BSL_EXIT
        request = OrderRequest(replacement_intent_id, view.account_id, contract, Side.SELL, quantity,
                               OrderKind.LIMIT, at, bid, reason=reason)
        logger.info('[BSL REPLACE] event=placement_request old_order=%s replacement_intent=%s '
                    'at=%s quote_at=%s age_seconds=%.3f floor=%s quantity=%d limit=%s',
                    old_order_id, replacement_intent_id, at.isoformat(), quote.as_of.isoformat(), age, floor, quantity, bid)
        result = journal.submit_live_exit(placement, request, at=at, account_view=trader.broker_account_view,
                                          request_refresh=refresh)
        new_order_id = result.order_id
        logger.info('[BSL REPLACE] event=placement_result old_order=%s new_order=%s replacement_intent=%s outcome=%s',
                    old_order_id, new_order_id, replacement_intent_id, result.outcome.value)
    except BrokerWriteThrottled as exc:
        return progress(ReplaceStatus.THROTTLED, str(exc))
    except JournalError as exc:
        return progress(ReplaceStatus.BLOCKED, str(exc))
    if result.outcome is PlacementOutcome.ACKNOWLEDGED:
        try:
            refresh()
        except Exception:
            logger.warning('[BSL REPLACE] Could not queue the broker account refresh')
    if result.outcome in (PlacementOutcome.REJECTED, PlacementOutcome.NOT_SENT):
        return progress(ReplaceStatus.BLOCKED, result.reason, result)
    return progress(ReplaceStatus.WAIT_REPLACEMENT, 'Replacement still working or unresolved', result)
