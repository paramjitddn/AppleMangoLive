"""Offline repricing of a working protective LIMIT from a supplied broker bid."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import logging
import math

from myQuant.live.angel_limit_placement import PlacementResult
from myQuant.live.execution_contract import aware, decimal_value
from myQuant.live.execution_journal import BrokerWriteThrottled, JournalError, is_protective_amendment_intent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BrokerSellQuote:
    symbol: str
    token: str
    exchange: str
    as_of: datetime
    bid_price: object
    bid_quantity: int
    minimum_sell_limit: object = None


class RepriceStatus(str, Enum):
    IDLE = 'IDLE'
    WAITING = 'WAITING'
    BLOCKED = 'BLOCKED'
    THROTTLED = 'THROTTLED'


@dataclass(frozen=True)
class RepriceProgress:
    status: RepriceStatus
    reason: str = ''
    result: PlacementResult | None = None


def executable_sell_bid(quote, *, at, max_quote_age_seconds, identity, available_since=None):
    """Validate a supplied bid and its price-protection evidence."""
    aware(at)
    if (isinstance(max_quote_age_seconds, bool) or not math.isfinite(max_quote_age_seconds)
            or max_quote_age_seconds <= 0):
        raise ValueError('Quote age limit must be positive and finite')
    if not isinstance(quote, BrokerSellQuote):
        raise ValueError('Executable bid unavailable')
    if (quote.symbol, quote.token, quote.exchange) != identity:
        raise ValueError('Quote does not match the protective LIMIT contract')
    aware(quote.as_of)
    age = (at - quote.as_of).total_seconds()
    if not 0 <= age <= max_quote_age_seconds:
        raise ValueError('Executable bid is stale or future-dated')
    if available_since is not None and quote.as_of < available_since:
        raise ValueError('Executable bid predates broker settlement')
    if type(quote.bid_quantity) is not int or quote.bid_quantity <= 0:
        raise ValueError('Executable bid has no verified quantity')
    bid = decimal_value(quote.bid_price, 'executable bid', positive=True)
    if quote.minimum_sell_limit is None:
        raise ValueError('Verified sell price-protection floor unavailable')
    floor = decimal_value(quote.minimum_sell_limit, 'permitted sell limit', positive=True)
    if bid < floor:
        raise ValueError('Executable bid is below the supplied price-protection floor')
    return bid, floor, age


def advance_stop_reprice(
    trader, modification, *, stop_intent_id, at, quote: BrokerSellQuote | None, max_quote_age_seconds: float,
) -> RepriceProgress:
    """Retain the released-stop entry point for existing offline callers."""
    return advance_protective_reprice(
        trader, modification, intent_id=stop_intent_id, at=at, quote=quote,
        max_quote_age_seconds=max_quote_age_seconds,
    )


def advance_protective_reprice(
    trader, modification, *, intent_id, at, quote: BrokerSellQuote | None, max_quote_age_seconds: float,
) -> RepriceProgress:
    """Work one existing protective exit using accepted snapshots and trusted quote inputs."""
    aware(at)
    if (isinstance(max_quote_age_seconds, bool) or not math.isfinite(max_quote_age_seconds)
            or max_quote_age_seconds <= 0):
        raise ValueError('Quote age limit must be positive and finite')
    journal = trader.intent_journal

    def blocked(reason, status=RepriceStatus.BLOCKED):
        key = (intent_id, status, reason)
        if getattr(trader, '_last_stop_reprice_warning', None) != key:
            trader._last_stop_reprice_warning = key
            logger.warning('[BSL REPRICE] event=hold intent=%s state=%s reason=%s', intent_id, status.value, reason)
        return RepriceProgress(status, reason)

    state = journal.state
    action = state['orders'].get(intent_id)
    if (state['run_profile'] != 'STREAM_LIVE' or action is None or action['phase'] != 'ACKNOWLEDGED'
            or state['flatten'] is None or not is_protective_amendment_intent(state, intent_id, action)):
        return RepriceProgress(RepriceStatus.IDLE)
    if journal.fault:
        return blocked(journal.fault)
    attempts = action.get('amendments')
    if attempts and attempts[-1]['phase'] == 'PENDING':
        return RepriceProgress(RepriceStatus.WAITING, 'Awaiting broker amendment evidence')
    view = trader.broker_account_view(at)
    if view is None or view.account_id != state['account_id']:
        return blocked('Broker account snapshot unavailable')
    order_id = action.get('triggered_order_id', action['order_id'])
    order = next((row for row in view.orders if row.order_id == order_id), None)
    if order is None or order.terminal or order.limit_price is None:
        return blocked('Working protective LIMIT unavailable')
    try:
        bid, floor, age = executable_sell_bid(
            quote, at=at, max_quote_age_seconds=max_quote_age_seconds,
            identity=(order.symbol, order.token, order.exchange),
        )
    except ValueError as exc:
        return blocked(str(exc))
    if bid >= order.limit_price:
        return RepriceProgress(RepriceStatus.IDLE, 'Current sell limit already reaches the best bid')

    try:
        result = journal.amend_live_protective_limit(
            modification, intent_id, bid, at=at, account_view=trader.broker_account_view,
            request_refresh=lambda: trader.source.request_account_refresh(force=True),
        )
    except BrokerWriteThrottled as exc:
        return blocked(str(exc), RepriceStatus.THROTTLED)
    except JournalError as exc:
        return blocked(str(exc))
    logger.info('[BSL REPRICE] event=bid intent=%s order=%s quote_at=%s age_seconds=%.3f bid=%s bid_qty=%d floor=%s',
                intent_id, order_id, quote.as_of.isoformat(), age, bid, quote.bid_quantity, floor)
    trader._last_stop_reprice_warning = None
    return RepriceProgress(RepriceStatus.WAITING, 'Awaiting broker amendment evidence', result)
