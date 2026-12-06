"""Settle legacy reduction orders and restore the remaining protection."""
from datetime import datetime, timedelta
from decimal import Decimal
import logging

from myQuant.live.bsl_protection import BSL_EXIT, BslProgress, BslState, broker_stop_progress
from myQuant.live.execution_contract import OrderKind, OrderRequest, Side
from myQuant.live.execution_journal import active_trade_orders


logger = logging.getLogger(__name__)


def recover_legacy_reduction(protection, state, entry, view, position, mark, at):
    """Keep the SELL slot until an older submission and its protection settle."""
    trader = protection.trader
    journal = protection.journal
    entry_id = state['entry_claim']
    plan = entry['reduction']
    order_intent = f'{entry_id}:reduce'
    restore_intent = f'{order_intent}/restore'
    orders = active_trade_orders(state)
    sell = orders.get(order_intent)
    restore = orders.get(restore_intent)
    stop_intent = plan['stop_intent']
    broker_orders = {order.order_id: order for order in view.orders}
    contract = protection.contract
    quantity = next((row.net_quantity for row in view.positions
                     if (row.symbol, row.token, row.exchange, row.product)
                     == (contract.symbol, contract.token, contract.exchange, 'INTRADAY')), 0)
    executed = sum(fill.quantity for fill in view.trades if sell and fill.side is Side.SELL
                   and fill.order_id == sell['order_id'])
    protection.observe_reduction(entry_id, position, executed, quantity, plan['starting'] - plan['keep'])
    if plan['outcome'] is not None:
        return False

    def finish(outcome):
        journal.finish_legacy_reduction(entry_id, outcome)
        logger.info('[LIVE REDUCTION] event=%s entry=%s requested=%d executed=%d remaining=%d',
                    outcome.lower(), entry_id, plan['starting'] - plan['keep'], executed, quantity)

    def cancel(intent):
        journal.cancel_live_strategy_reduction(
            protection.cancellation, intent, at=at, account_view=trader.broker_account_view,
            request_refresh=protection._request_refresh,
        )

    if quantity == 0:
        if not journal.blockers() and not view.completion_blockers() and journal._known_terminal_orders_visible(view):
            finish('FLAT')
        return False
    if quantity < 0 or quantity > plan['starting'] or position is None or position.current_quantity != quantity:
        protection.progress = BslProgress(BslState.UNVERIFIED)
        return True
    stop = orders.get(stop_intent)
    if stop is not None and restore is None:
        progress = broker_stop_progress(stop, broker_orders, quantity)
        if stop['phase'] == 'TERMINAL' and progress.state is not BslState.TRIGGERED:
            progress = BslProgress(BslState.UNPROTECTED, quantity, progress.trigger)
        protection.progress = progress
    latest_fill = max((fill.executed_at for fill in view.trades
                       if (fill.symbol, fill.exchange, fill.product)
                       == (contract.symbol, contract.exchange, 'INTRADAY')), default=None)
    bid = mark.bid_price if mark is not None and latest_fill is not None and mark.as_of >= latest_fill else None
    if (stop_intent is not None and bid is not None
            and bid <= Decimal(orders[stop_intent]['request']['trigger_price'])
            and state['flatten'] is None):
        trader._begin_flatten(BSL_EXIT, at=at)
        state = journal.state
    if sell is not None and sell['phase'] != 'TERMINAL':
        deadline = datetime.fromisoformat(sell['submitted_at']) + timedelta(seconds=plan['seconds'])
        if state['flatten'] is not None or at >= deadline:
            cancel(order_intent)
        return True
    if state['flatten'] is not None:
        return False
    if restore is not None:
        progress = broker_stop_progress(restore, broker_orders, quantity)
        protection.progress = progress
        if progress.state is BslState.ARMED:
            finish('RESTORED')
        elif progress.state is BslState.TRIGGERED or restore['phase'] == 'TERMINAL':
            trader._begin_flatten(BSL_EXIT, at=at)
        return True

    if stop is None:
        finish('SUPERSEDED')
        return False

    progress = protection.progress
    if progress.state is BslState.TRIGGERED:
        trader._begin_flatten(BSL_EXIT, at=at)
        return True
    if stop['phase'] != 'TERMINAL':
        if progress.state is BslState.ARMED and stop['order_id'] not in state['cancellations']:
            finish('SUPERSEDED')
            return False
        return True
    row = broker_orders.get(stop['order_id'])
    if row is None or journal.blockers():
        return True
    if row.status != 'CANCELLED' or row.filled_quantity != 0:
        trader._begin_flatten(BSL_EXIT, at=at)
        return True
    if bid is None:
        return True
    request = OrderRequest(
        restore_intent, view.account_id, contract, Side.SELL, quantity, OrderKind.STOP_LIMIT,
        at, Decimal(stop['request']['limit_price']), trigger_price=progress.trigger, reason=stop['request']['reason'],
    )
    journal.submit_live_protection(
        protection.placement, request, at=at, account_view=trader.broker_account_view,
        request_refresh=protection._request_refresh,
    )
    if restore_intent in journal.state['orders']:
        protection.progress = BslProgress(BslState.PENDING, quantity, progress.trigger)
    return True
