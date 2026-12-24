"""Normalize the selected NFO option's SmartAPI SnapQuote bid for live risk."""
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import logging

from myQuant.live.angel_policy import IST
from myQuant.live.stop_repricing import BrokerSellQuote

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TopOfBook:
    bid: tuple[Decimal, int] | None
    ask: tuple[Decimal, int] | None


def _depth_levels(rows, *, flag, tick_size):
    if not isinstance(rows, (tuple, list)) or len(rows) > 5:
        raise ValueError('Invalid number of SnapQuote depth rows')
    levels = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError('Invalid SnapQuote depth row')
        side, quantity, raw_price = (row.get(key) for key in ('flag', 'quantity', 'price'))
        if (type(side) is not int or side != flag or type(quantity) is not int or quantity < 0
                or type(raw_price) is not int or raw_price < 0):
            raise ValueError('Invalid SnapQuote depth side, quantity or price')
        if quantity == 0:
            continue
        price = Decimal(raw_price) / 100
        if not price or price % tick_size or price in levels:
            raise ValueError('Invalid SnapQuote price level')
        levels[price] = quantity
    return levels


def decode_snap_quote_levels(raw, tick_size):
    """Use one wire-side, tick and crossing check for live risk and offline evidence."""
    bids = _depth_levels(raw.get('best_5_buy_data'), flag=1, tick_size=tick_size)
    asks = _depth_levels(raw.get('best_5_sell_data'), flag=0, tick_size=tick_size)
    if bids and asks and max(bids) > min(asks):
        raise ValueError('Crossed SnapQuote book')
    return bids, asks


def decode_snap_quote_depth(raw, tick_size):
    bids, asks = decode_snap_quote_levels(raw, tick_size)
    bid, ask = max(bids, default=None), min(asks, default=None)
    return TopOfBook((bid, bids[bid]) if bid is not None else None,
                     (ask, asks[ask]) if ask is not None else None)


class LiveBid:
    """Cache one validated book from one subscribed connection generation."""

    def __init__(self, contract, max_age_seconds):
        self.contract = contract
        self.tick_size = Decimal(str(contract.tick_size))
        self.max_age_seconds = float(max_age_seconds)
        self.generation = None
        self.mark = None
        self.last_book = None
        self.reason = 'LIVE_BID_DISCONNECTED'
        self.reported_reason = None

    def connection_changed(self, status, generation):
        subscribed = generation if status == 'SUBSCRIBED' else None
        if self.generation != subscribed:
            self.generation = subscribed
            self.mark = None
            self.last_book = None
            self.reason = 'LIVE_BID_AWAITING_BOOK' if subscribed is not None else 'LIVE_BID_DISCONNECTED'

    def record_invalid_frame(self, generation):
        if generation == self.generation:
            self.reason = 'LIVE_BID_INVALID_FRAME'

    def _fresh(self, observed_at, now):
        return (observed_at.astimezone(IST).date() == now.astimezone(IST).date()
                and 0 <= (now - observed_at).total_seconds() <= self.max_age_seconds)

    def observe(self, tick):
        if self.generation is None or tick.connection_generation != self.generation:
            return
        raw = tick.raw
        contract = self.contract
        if (tick.source != 'BROKER_STREAM' or not tick.identity_valid or tick.symbol != contract.symbol
                or raw.get('token') != contract.token
                or type(raw.get('exchange_type')) is not int or raw['exchange_type'] != 2):
            self.reason = 'LIVE_BID_WRONG_CONTRACT'
            return
        if type(raw.get('subscription_mode')) is not int or raw['subscription_mode'] != 3:
            self.reason = 'LIVE_BID_SNAP_QUOTE_REQUIRED'
            return
        sequence = raw.get('sequence_number')
        timestamp = raw.get('exchange_timestamp')
        if (type(sequence) is not int or sequence <= 0 or type(timestamp) is not int or timestamp < 10**12
                or tick.exchange_ts is None or not self._fresh(tick.exchange_ts, tick.ingest_ts)):
            self.reason = 'LIVE_BID_INVALID_TIME_OR_SEQUENCE'
            return
        if self.last_book is not None:
            previous_time, previous_sequence = self.last_book
            if tick.exchange_ts < previous_time or sequence <= previous_sequence:
                self.reason = 'LIVE_BID_OUT_OF_ORDER'
                return
        try:
            book = decode_snap_quote_depth(raw, self.tick_size)
        except (ValueError, ArithmeticError):
            self.reason = 'LIVE_BID_MALFORMED_BOOK'
            return
        self.last_book = (tick.exchange_ts, sequence)
        if book.bid is None:
            self.mark = None
            self.reason = 'LIVE_BID_EMPTY'
            return book
        self.mark = BrokerSellQuote(contract.symbol, contract.token, contract.exchange,
                                    tick.exchange_ts, *book.bid)
        self.reason = 'LIVE_BID_READY'
        return book

    def current(self, at, transport_generation, health):
        mark = self.mark
        reason = self.reason
        if self.generation is None or self.generation != transport_generation:
            mark, reason = None, 'LIVE_BID_DISCONNECTED'
        elif mark is not None and not self._fresh(mark.as_of, at):
            self.mark = None
            self.reason = 'LIVE_BID_STALE'
            mark, reason = None, 'LIVE_BID_STALE'
        if reason != self.reported_reason:
            (logger.info if reason == 'LIVE_BID_READY' else logger.warning)(
                '[LIVE BID] reason=%s usable=%s generation=%s', reason, mark is not None, self.generation)
            health.record_live_bid_status(reason)
            self.reported_reason = reason
        return mark
