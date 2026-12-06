"""Project strategy exit history from the shared, reconciled live account view."""
from datetime import datetime
from decimal import Decimal

from myQuant.live.bsl_protection import BSL_EXIT, INITIAL_BSL, INITIAL_BSL_REJECTED, TP1_RATCHET, tp1_handoff_order_ids
from myQuant.live.execution_contract import Side
from myQuant.live.execution_journal import order_entry_intent


def publish_confirmed_exit_history(view, state, manager, strategy):
    published = {(event.position_id, event.is_final_exit) for event in strategy.exit_pattern_history}
    sales_by_entry = {}
    orders = {}
    for intent, action in state['orders'].items():
        order_id = action.get('triggered_order_id', action['order_id'])
        if order_id is not None and action['request']['side'] == Side.SELL.value:
            orders[order_id] = (order_entry_intent(state, intent, action), action)
    for fill in view.trades:
        if fill.side is Side.SELL and fill.order_id in orders:
            entry_id, _ = orders[fill.order_id]
            sales_by_entry.setdefault(entry_id, []).append(fill)

    def execution_key(fill):
        # Angel One reports whole-second execution times. The SELL slot
        # serializes submissions, which breaks ties between different orders.
        _, action = orders[fill.order_id]
        submitted = datetime.fromisoformat(action.get('submitted_at', action['request']['created_at']))
        return fill.executed_at, submitted, fill.order_id

    # Replay the previous BUY first when both trades appear in a single snapshot.
    for entry_id in sorted(sales_by_entry, key=lambda intent: intent == state['entry_claim']):
        entry = state['orders'][entry_id]
        position_id = entry['order_id']
        if (position_id, True) in published:
            continue
        position = manager.confirmed_position(position_id)
        if position is None:
            continue
        completed_at = entry.get('completed_at')
        if not completed_at and ((position_id, False) in published or not entry.get('tp1_quantity')):
            continue
        sales = sorted(sales_by_entry[entry_id], key=execution_key)
        if completed_at and (sum(fill.quantity for fill in sales) != position.initial_quantity
                             or sales[-1].executed_at > datetime.fromisoformat(completed_at)):
            continue

        if (position_id, False) not in published:
            tp1_ids = tp1_handoff_order_ids(state, entry_id)
            tp1_fills = [fill for fill in sales if fill.order_id in tp1_ids]
            if tp1_fills and sum(fill.quantity for fill in tp1_fills) == entry.get('tp1_quantity'):
                last_tp1 = execution_key(tp1_fills[-1])
                sold_at_tp1 = sum(fill.quantity for fill in sales if execution_key(fill) <= last_tp1)
                remaining = position.initial_quantity - sold_at_tp1
                if remaining > 0:
                    _publish(strategy, position, tp1_fills, 'Take Profit 1', remaining=remaining)
        if completed_at:
            final_order_id = sales[-1].order_id
            _, action = orders[final_order_id]
            fills = [fill for fill in sales if fill.order_id == final_order_id]
            _publish(strategy, position, fills, action['request']['reason'], remaining=0,
                     flatten_requested_reason=entry.get('flatten_requested_reason'))


def _publish(strategy, position, fills, reason, *, remaining, flatten_requested_reason=None):
    quantity = sum(fill.quantity for fill in fills)
    proceeds = sum((fill.price * fill.quantity for fill in fills), Decimal(0))
    entry_price = position.confirmed_average_price
    broker_outcome = {
        INITIAL_BSL: 'BSL', BSL_EXIT: 'BSL', INITIAL_BSL_REJECTED: 'BSL_REJECTED', TP1_RATCHET: 'RATCHET_STOP',
    }.get(reason)
    strategy.record_confirmed_live_exit(
        reason=reason, price=proceeds / quantity, at=max(fill.executed_at for fill in fills),
        position_id=position.position_id, entry_price=entry_price,
        is_final_exit=remaining == 0, quantity=quantity, remaining_quantity=remaining,
        gross_pnl=float(proceeds - entry_price * quantity), broker_outcome=broker_outcome,
        broker_order_ids=tuple(sorted({fill.order_id for fill in fills})),
        flatten_requested_reason=flatten_requested_reason,
    )
