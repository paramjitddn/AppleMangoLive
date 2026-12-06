"""Manage the offline protective exit through the single SELL slot."""
from dataclasses import replace
from datetime import datetime
import logging

from myQuant.core.position_manager import ExitReason
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.bsl_protection import BSL_EXIT, INITIAL_BSL_REJECTED
from myQuant.live.execution_contract import OrderKind, OrderRequest, Side
from myQuant.live.execution_journal import active_trade_orders
from myQuant.live.stop_replacement import advance_protective_replacement
from myQuant.live.stop_repricing import advance_protective_reprice


logger = logging.getLogger(__name__)
PARTIAL_BUY_EXIT = "Flatten after partial BUY cancellation"


def strategy_flatten_requires_bid(objective):
    reason = objective['reason']
    return (objective.get('require_fresh_bid', False)
            or reason in (ExitReason.TRAILING_STOP.value, INITIAL_BSL_REJECTED)
            or reason.split('-', 1)[0] in ('CTS1', 'CTS2'))


def working_partial_buy(view, entry):
    """Return the exact working BUY when the shared account view confirms some fills."""
    if entry is None or entry['phase'] != 'ACKNOWLEDGED':
        return None
    return next((
        order for order in view.orders
        if order.order_id == entry['order_id'] and order.side == Side.BUY.value and not order.terminal
        and order.filled_quantity is not None and 0 < order.filled_quantity < entry['request']['quantity']
    ), None)


def advance_live_flatten(trader, placement, cancellation, *, contract, at, bid,
                         protective_modification=None, protective_price_floor=None,
                         protective_modification_unavailable=None, submit_flatten=None, cancel_stop=None,
                         cancel_partial_buy=None):
    """Reduce a broker-confirmed long under the already persisted flatten objective."""
    journal = trader.intent_journal
    state = journal.state
    objective = state['flatten']
    if objective is None:
        return
    quantity = None

    def report(status, detail):
        key = (objective['at'], status, quantity, detail)
        if getattr(trader, '_last_live_flatten_status', None) != key:
            trader._last_live_flatten_status = key
            level = logging.WARNING if status in {'BLOCKED', 'REVIEW'} else logging.INFO
            logger.log(level, '[LIVE FLATTEN] event=status state=%s reason=%s remaining=%s detail=%s',
                       status, objective['reason'], quantity, detail)

    def protective_quote():
        # The offline provider supplies a floor for this contract and quote
        # time, or None when the floor cannot be verified.
        if bid is None or protective_price_floor is None:
            return None
        return replace(bid, minimum_sell_limit=protective_price_floor(bid))

    def advance_replacement(intent_id, replacement_intent, *, confirmed_unavailable=False):
        advance_protective_replacement(
            trader, placement, cancellation, intent_id=intent_id, replacement_intent_id=replacement_intent,
            contract=contract, at=at, quote=protective_quote(),
            max_quote_age_seconds=trader.config['feed_health']['live_bid_max_age_sec'],
            modification_unavailable=confirmed_unavailable,
        )

    status = trader.broker_account_status(at)
    view = status.execution_view
    if view is None or journal.fault:
        report('BLOCKED', journal.fault or status.blocker)
        return

    def working_limit(action):
        order_id = action.get('triggered_order_id', action['order_id'])
        return next((row for row in view.orders if row.order_id == order_id
                     and not row.terminal and (row.kind, row.variety) == ('LIMIT', 'NORMAL')), None)

    def manage_protective_limit(intent_id, action, order):
        attempts = action.get('amendments')
        if (order is not None and protective_modification_unavailable is not None and attempts
                and attempts[-1]['phase'] == 'REJECTED' and attempts[-1]['order_id'] == order.order_id
                and protective_modification_unavailable(order, attempts[-1]) is True):
            advance_replacement(intent_id, f'{intent_id}:replacement', confirmed_unavailable=True)
            return
        advance_protective_reprice(
            trader, protective_modification, intent_id=intent_id, at=at, quote=protective_quote(),
            max_quote_age_seconds=trader.config['feed_health']['live_bid_max_age_sec'],
        )

    entry_id = state['entry_claim']
    entry = state['orders'].get(entry_id)
    identity = (contract.symbol, contract.token, contract.exchange, 'INTRADAY')
    quantity = next((row.net_quantity for row in view.positions
                     if (row.symbol, row.token, row.exchange, row.product) == identity), 0)
    if quantity < 0 or any(row.net_quantity and (row.symbol, row.token, row.exchange, row.product) != identity
                          for row in view.positions):
        report('REVIEW', 'Broker exposure is outside the supported long position')
        return
    refresh = lambda: trader.source.request_account_refresh(force=True)
    account_view = trader.broker_account_view
    if entry is not None and entry['phase'] != 'TERMINAL':
        if cancel_partial_buy is not None and working_partial_buy(view, entry) is not None:
            cancel_partial_buy(at)
        else:
            journal.cancel_live_entry(cancellation, at=at, account_view=account_view, request_refresh=refresh)
        report('WAIT_BUY', 'Awaiting terminal BUY and its confirmed fills')
        return

    trade_orders = active_trade_orders(state)
    if (objective['reason'] == INITIAL_BSL_REJECTED
            and 'placement_rejection' in trade_orders.get(f'{entry_id}:initial-bsl', {})
            and view.as_of <= datetime.fromisoformat(objective['at'])):
        report('BLOCKED', 'Awaiting broker confirmation after the initial stop rejection')
        return
    plans = [(intent, row['replacement']) for intent, row in trade_orders.items() if 'replacement' in row]
    if len(plans) > 1:
        report('REVIEW', 'Multiple replacement plans claim the protective SELL slot')
        return
    if plans:
        owner_intent, plan = plans[0]
        # A durable plan owns the slot even after cancellation leaves the
        # broker book without a working SELL.
        advance_replacement(owner_intent, plan['intent_id'])
        return

    if quantity == 0:
        if not view.completion_blockers() and not journal.blockers():
            report('FLAT', 'Broker confirmed flat and settled')
        else:
            report('BLOCKED', 'Zero net quantity awaits order and fill settlement')
        return

    intent = f'{entry_id}:flatten'
    prior = state['orders'].get(intent)
    if prior is not None:
        if prior['phase'] == 'TERMINAL':
            report('REVIEW', 'Protective LIMIT settled with exposure remaining')
        else:
            if protective_modification is not None and prior['phase'] == 'ACKNOWLEDGED':
                manage_protective_limit(intent, prior, working_limit(prior))
            report('WAIT_SELL', 'Protective LIMIT still working or its outcome is unresolved')
        return

    latest_fill = max((fill.executed_at for fill in trader.position_manager.confirmed_executions
                       if fill.contract == contract), default=None)
    executable_bid = bid is not None and latest_fill is not None and bid.as_of >= latest_fill
    working = [(key, row) for key, row in trade_orders.items() if row['phase'] != 'TERMINAL']
    if working:
        if len(working) == 1:
            stop_intent, order = working[0]
            if order['request']['kind'] == OrderKind.STOP_LIMIT.value:
                released = working_limit(order)
                if released is not None and protective_modification is not None:
                    manage_protective_limit(stop_intent, order, released)
                elif released is None and objective['reason'] != BSL_EXIT:
                    if strategy_flatten_requires_bid(objective) and not executable_bid:
                        report('BLOCKED', 'Retaining the working stop until a fresh exit bid is available')
                        return
                    # The journal allows cancellation only while the exact
                    # stop is trigger-pending.
                    if cancel_stop is not None:
                        cancel_stop(stop_intent, at)
                    else:
                        result = journal.cancel_live_flatten_stop(
                            cancellation, stop_intent, at=at, account_view=account_view, request_refresh=refresh,
                        )
                        if result is not None:
                            logger.info('[LIVE FLATTEN] event=stop_cancel intent=%s order=%s outcome=%s error_code=%s',
                                        stop_intent, order['order_id'], result.outcome.value, result.error_code)
        report('WAIT_SELL', 'An existing SELL or its cancellation still owns the slot')
        return
    if journal.blockers() or any(not order.terminal for order in view.orders) or entry is None:
        report('BLOCKED', 'Broker and journal have yet to release the SELL slot')
        return

    if not executable_bid:
        report('BLOCKED', 'Awaiting a fresh executable bid at or after the latest confirmed fill')
        return
    request = OrderRequest(intent, view.account_id, contract, Side.SELL, quantity,
                           OrderKind.LIMIT, at, bid.bid_price, reason=objective['reason'])
    if submit_flatten is not None:
        submit_flatten(request, at, bid)
        logger.info('[LIVE FLATTEN] event=dispatch_queued intent=%s quantity=%d limit=%s bid_qty=%d quote_at=%s',
                    intent, quantity, bid.bid_price, bid.bid_quantity, bid.as_of.isoformat())
        report('WAIT_SELL', 'Protective LIMIT still working or its outcome is unresolved')
        return
    result = journal.submit_live_exit(placement, request, at=at, account_view=account_view, request_refresh=refresh)
    logger.info('[LIVE FLATTEN] event=placement intent=%s order=%s outcome=%s quantity=%d limit=%s '
                'bid_qty=%d quote_at=%s error_code=%s',
                intent, result.order_id, result.outcome.value, quantity, bid.bid_price,
                bid.bid_quantity, bid.as_of.isoformat(), result.error_code)
    if result.outcome is PlacementOutcome.ACKNOWLEDGED:
        try:
            refresh()
        except Exception:
            logger.warning('[LIVE FLATTEN] Could not queue the broker account refresh')
    if result.outcome in (PlacementOutcome.REJECTED, PlacementOutcome.NOT_SENT):
        report('REVIEW', result.reason)
    else:
        report('WAIT_SELL', 'Protective LIMIT still working or its outcome is unresolved')
