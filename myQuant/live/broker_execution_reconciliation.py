"""Project linked live fills from accepted broker snapshots into the engine ledger."""
from datetime import date, datetime
from decimal import Decimal
import logging

from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import Fill, OptionContract, OrderKind, OrderObservation, OrderRequest, OrderStatus, Side
from myQuant.live.execution_journal import order_entry_intent
from myQuant.live.execution_updates import ExecutionReconciliationRequired

logger = logging.getLogger(__name__)


def _recorded_request(record):
    contract = record['contract']
    return OrderRequest(
        record['intent_id'], record['account_id'],
        OptionContract(**(contract | {'expiry': date.fromisoformat(contract['expiry'])})),
        Side(record['side']), record['quantity'], OrderKind(record['kind']),
        datetime.fromisoformat(record['created_at']), record['limit_price'], record['trigger_price'],
        product=record['product'], validity=record['validity'], tag=record['tag'], reason=record['reason'],
    )


def apply_broker_executions(view, observed_at, journal, manager) -> tuple[bool, int]:
    """Return whether a linked order needs rereading, and how many fills posted."""
    state = journal.state
    if state['account_id'] != view.account_id or state['run_profile'] != 'STREAM_LIVE':
        raise ExecutionReconciliationRequired('Broker snapshot does not match the live journal')
    if view.trades is None:
        return False, 0
    trade_day = view.as_of.astimezone(IST).date()
    if observed_at.astimezone(IST).date() != trade_day:
        raise ExecutionReconciliationRequired('Broker observation crossed the market date boundary')

    journal.observe_stop_children(view)
    journal.observe_protective_amendments(view)
    state = journal.state

    actions = {}
    stop_parents = set()
    stop_children = set()
    amended_at = {}
    replacement_orders = {}
    for intent_id, action in state['orders'].items():
        order_id = action.get('triggered_order_id', action['order_id'])
        if order_id is not None:
            if order_id in actions:
                raise ExecutionReconciliationRequired('Broker order ID is linked to multiple intents')
            actions[order_id] = (order_entry_intent(state, intent_id, action), action['request'])
            if action.get('amendments'):
                amended_at[order_id] = datetime.fromisoformat(action['amendments'][-1]['at'])
        if 'triggered_order_id' in action:
            stop_parents.add(action['order_id'])
            stop_children.add(order_id)
        plan = action.get('replacement')
        if plan is not None:
            replacement_orders[plan['order_id']] = (plan['intent_id'], 'old')
            replacement_id = state['orders'].get(plan['intent_id'], {}).get('order_id')
            if replacement_id is not None:
                replacement_orders[replacement_id] = (plan['intent_id'], 'new')
    if not actions:
        return False, 0
    active_id = state['entry_claim']
    historical_ids = {order_id for order_id, (owner, _) in actions.items() if owner != active_id}
    if historical_ids and not historical_ids <= {order.order_id for order in view.orders if order.terminal}:
        return True, 0

    trades_by_order = {}
    for trade in view.trades:
        if trade.order_id in stop_parents:
            raise ExecutionReconciliationRequired('Broker reports executions against a linked stop parent')
        if trade.order_id in actions:
            trades_by_order.setdefault(trade.order_id, []).append(trade)
    published_order_ids = {order.order_id for order in view.orders}
    pending = any(order_id not in published_order_ids for order_id in trades_by_order)
    applied_ids = {}
    for fill in manager.confirmed_executions:
        applied_ids.setdefault(fill.order_id, set()).add(fill.fill_id)
    settled = set()
    applications = []
    historical_net = 0
    for order in view.orders:
        action = actions.get(order.order_id)
        if action is None:
            continue
        owner_id, record = action
        owner = state['orders'][owner_id]
        position_id = owner['order_id']
        request = _recorded_request(record)
        contract = request.contract
        if request.created_at.astimezone(IST).date() != trade_day or any(
            actual is not None and actual != expected for actual, expected in (
                (order.token, contract.token), (order.symbol, contract.symbol),
                (order.exchange, contract.exchange), (order.product, request.product),
                (order.side, request.side.value),
            )
        ):
            raise ExecutionReconciliationRequired('Broker order contradicts its recorded intent')
        trades = trades_by_order.get(order.order_id, ())
        if any(
            trade.symbol != contract.symbol or trade.exchange != contract.exchange
            or trade.product != request.product or trade.side is not request.side
            or (trade.token is not None and trade.token != contract.token)
            or not request.created_at.replace(microsecond=0) <= trade.executed_at <= observed_at
            for trade in trades
        ):
            raise ExecutionReconciliationRequired('Broker trade contradicts its recorded order')

        missing_applied = applied_ids.get(order.order_id, set()) - {trade.fill_id for trade in trades}
        quantity = sum(trade.quantity for trade in trades)
        reported = order.filled_quantity
        if owner_id != active_id:
            if missing_applied or reported is None or quantity != reported:
                return True, 0
            completed = datetime.fromisoformat(owner['completed_at'])
            if any(trade.executed_at > completed for trade in trades):
                raise ExecutionReconciliationRequired('Broker reports a new fill after trade completion')
            historical_net += quantity if request.side is Side.BUY else -quantity
        if missing_applied:
            pending = True
            continue
        if quantity > request.quantity or (reported is not None and reported > request.quantity):
            raise ExecutionReconciliationRequired('Broker fill count exceeds the recorded order quantity')
        if order.status == 'REJECTED' and (quantity or reported):
            raise ExecutionReconciliationRequired('Rejected broker order reports an execution')
        if reported is None or quantity > reported:
            pending |= bool(trades) or order.terminal
            continue
        pending |= quantity < reported
        if order.terminal and quantity == reported:
            if order.status in ('COMPLETE', 'COMPLETED') and quantity != request.quantity:
                if request.kind is OrderKind.STOP_LIMIT and not quantity and order.order_id not in stop_children:
                    # A completed parent with zero fills can mean child publication is lagging.
                    pending = True
                    continue
                raise ExecutionReconciliationRequired('Completed broker order reports an incomplete quantity')
            settled.add(order.order_id)
        if not quantity:
            continue

        average = sum((trade.price * trade.quantity for trade in trades), Decimal(0)) / quantity
        remaining = request.quantity - quantity
        # This is the confirmed execution prefix. Terminal/cancel settlement
        # is recorded separately only after all reported executions are applied.
        observation = OrderObservation(
            order.order_id, request, OrderStatus.PARTIALLY_FILLED if remaining else OrderStatus.FILLED,
            quantity, remaining, 0, average, observed_at,
        )
        for trade in trades:
            applications.append((owner_id, position_id, observation, Fill(
                trade.fill_id, trade.order_id, view.account_id, contract, trade.side,
                trade.quantity, trade.price, trade.executed_at,
            )))

    if historical_net:
        raise ExecutionReconciliationRequired('Completed trade no longer reconciles flat')

    applied = 0
    # Rebuild the closed trade first, even when Angel One reports its final
    # SELL and the next BUY in the same second.
    for owner_id, position_id, order, fill in sorted(
        applications, key=lambda item: (item[0] == active_id, item[3].executed_at, item[3].side is Side.SELL),
    ):
        manager.bind_execution_order(order, position_id=position_id, entry_decision_id=owner_id)
        posted = manager.apply_confirmed_execution(order, fill)
        applied += posted
        if posted and order.order_id in amended_at and fill.executed_at >= amended_at[order.order_id].replace(microsecond=0):
            logger.info('[BSL REPRICE] event=fill order=%s fill=%s quantity=%d price=%s at=%s',
                        order.order_id, fill.fill_id, fill.quantity, fill.price, fill.executed_at.isoformat())
        if posted and order.order_id in replacement_orders:
            replacement_intent, leg = replacement_orders[order.order_id]
            logger.info('[BSL REPLACE] event=fill replacement_intent=%s leg=%s order=%s fill=%s quantity=%d price=%s',
                        replacement_intent, leg, order.order_id, fill.fill_id, fill.quantity, fill.price)

    journal.observe_broker_view(view, settled_order_ids=settled, observed_at=observed_at)
    return pending, applied
