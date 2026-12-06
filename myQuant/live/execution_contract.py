"""Immutable execution records. An acknowledgement is never an execution."""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Protocol, runtime_checkable


def decimal_value(value: object, name: str, *, positive: bool = False, signed: bool = False) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f'{name} must be a finite number')
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f'{name} must be a finite number') from exc
    if not number.is_finite():
        raise ValueError(f'{name} must be a finite number')
    if (positive and number <= 0) or (not signed and number < 0):
        raise ValueError(f'{name} must be finite and {"positive" if positive else "nonnegative"}')
    return number


def integer(value, name, *, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise ValueError(f'{name} must be a {"positive" if positive else "nonnegative"} integer')


def aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Execution observations require timezone-aware datetime values')


def identifier(value, name):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f'{name} must be a nonempty, trimmed string')


def direct_tp1_target_intent(entry_id, attempt):
    return f'{entry_id}:direct-tp1:{attempt}/target'


class Side(str, Enum):
    BUY = 'BUY'
    SELL = 'SELL'


class OrderKind(str, Enum):
    LIMIT = 'LIMIT'
    STOP_LIMIT = 'STOPLOSS_LIMIT'
    MARKET = 'MARKET'
    STOP_MARKET = 'STOPLOSS_MARKET'


class OrderStatus(str, Enum):
    SUBMISSION_UNKNOWN = 'SUBMISSION_UNKNOWN'
    OPEN = 'OPEN'
    TRIGGER_PENDING = 'TRIGGER_PENDING'
    PARTIALLY_FILLED = 'PARTIALLY_FILLED'
    FILLED = 'FILLED'
    CANCELLED = 'CANCELLED'
    REJECTED = 'REJECTED'


@dataclass(frozen=True)
class InitialProtection:
    """The entry's durable BSL plan. An absent arming distance means immediate."""
    distance: Decimal
    limit_gap: Decimal
    arming_distance: Decimal | None = None

    def __post_init__(self):
        for field in ('distance', 'limit_gap'):
            object.__setattr__(self, field, decimal_value(getattr(self, field), field, positive=True))
        if self.arming_distance is not None:
            object.__setattr__(self, 'arming_distance',
                               decimal_value(self.arming_distance, 'arming distance', positive=True))


@dataclass(frozen=True)
class OptionContract:
    symbol: str
    token: str
    expiry: date
    lot_size: int
    tick_size: Decimal
    freeze_quantity: int
    underlying: str = 'NIFTY'
    exchange: str = 'NFO'
    instrument_type: str = 'OPTIDX'

    @classmethod
    def from_snapshot(cls, snapshot, *, freeze_quantity):
        """Reuse the existing normalized contract; freeze data must be explicit."""
        from myQuant.utils.contract_snapshot import ContractSnapshot
        if not isinstance(snapshot, ContractSnapshot) or not snapshot.expiry:
            raise ValueError('A selected contract snapshot with expiry is required')
        text = snapshot.expiry
        try:
            expiry = date.fromisoformat(text)
        except ValueError:
            months = {name: index for index, name in enumerate(
                ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'), 1)}
            try:
                if len(text) != 9:
                    raise ValueError('Invalid master expiry')
                expiry = date(int(text[5:]), months[text[2:5].upper()], int(text[:2]))
            except (KeyError, ValueError) as exc:
                raise ValueError('Snapshot expiry must use ISO or DDMMMYYYY format') from exc
        return cls(snapshot.symbol, snapshot.token, expiry, snapshot.lot_size,
                   snapshot.tick_size, freeze_quantity, exchange=snapshot.exchange,
                   instrument_type=snapshot.instrument_type)

    def __post_init__(self):
        for name in ('symbol', 'token', 'underlying', 'exchange', 'instrument_type'):
            identifier(getattr(self, name), name)
        if type(self.expiry) is not date:
            raise ValueError('expiry must be a date')
        integer(self.lot_size, 'lot_size', positive=True)
        integer(self.freeze_quantity, 'freeze_quantity', positive=True)
        if self.freeze_quantity < self.lot_size:
            raise ValueError('freeze_quantity must cover at least one lot')
        object.__setattr__(self, 'tick_size', decimal_value(self.tick_size, 'tick_size', positive=True))


@dataclass(frozen=True)
class OrderRequest:
    intent_id: str
    account_id: str
    contract: OptionContract
    side: Side
    quantity: int
    kind: OrderKind
    created_at: datetime
    limit_price: Decimal | None = None
    trigger_price: Decimal | None = None
    product: str = 'INTRADAY'
    validity: str = 'DAY'
    tag: str = ''
    reason: str = ''

    def __post_init__(self):
        identifier(self.intent_id, 'intent_id')
        identifier(self.account_id, 'account_id')
        identifier(self.product, 'product')
        identifier(self.validity, 'validity')
        if not isinstance(self.contract, OptionContract):
            raise ValueError('contract must be an OptionContract')
        if not isinstance(self.side, Side) or not isinstance(self.kind, OrderKind):
            raise ValueError('side and kind must use the execution enums')
        integer(self.quantity, 'quantity', positive=True)
        aware(self.created_at)
        for name in ('limit_price', 'trigger_price'):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, decimal_value(value, name, positive=True))
        if self.kind in (OrderKind.LIMIT, OrderKind.STOP_LIMIT) and self.limit_price is None:
            raise ValueError('Limit orders require limit_price')
        if self.kind in (OrderKind.STOP_LIMIT, OrderKind.STOP_MARKET):
            if self.trigger_price is None:
                raise ValueError('Stop orders require trigger_price')
        elif self.trigger_price is not None:
            raise ValueError('Non-stop orders cannot specify trigger_price')
        if not isinstance(self.tag, str) or not isinstance(self.reason, str):
            raise ValueError('tag and reason must be strings')


@dataclass(frozen=True)
class PaperBuyLimitAmendment:
    """Price-only change to a single simulated BUY."""

    price: Decimal
    accepted: bool | None = None
    effective_at: datetime | None = None
    reason: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'price', decimal_value(self.price, 'amendment price', positive=True))
        if self.accepted is not None and type(self.accepted) is not bool:
            raise ValueError('Amendment acceptance must be bool or pending')
        if self.accepted is True:
            aware(self.effective_at)
        elif self.effective_at is not None:
            raise ValueError('Only a confirmed amendment has an effective time')
        if not isinstance(self.reason, str) or (self.accepted is False and not self.reason.strip()):
            raise ValueError('A rejected amendment requires a reason')


@dataclass(frozen=True)
class OrderObservation:
    order_id: str
    request: OrderRequest
    status: OrderStatus
    filled_quantity: int
    remaining_quantity: int
    released_quantity: int
    average_price: Decimal | None
    observed_at: datetime
    reason: str = ''
    cancel_requested: bool = False
    cancel_confirmed_filled_quantity: int | None = None
    paper_buy_amendment: PaperBuyLimitAmendment | None = None

    def __post_init__(self):
        identifier(self.order_id, 'order_id')
        if not isinstance(self.request, OrderRequest) or not isinstance(self.status, OrderStatus):
            raise ValueError('Invalid observation request or status')
        if not isinstance(self.reason, str):
            raise ValueError('Observation reason must be a string')
        aware(self.observed_at)
        if self.observed_at < self.request.created_at:
            raise ValueError('Observation predates its request')
        for name in ('filled_quantity', 'remaining_quantity', 'released_quantity'):
            integer(getattr(self, name), name)
        if self.filled_quantity + self.remaining_quantity + self.released_quantity != self.request.quantity:
            raise ValueError('Observed quantities must reconcile to requested quantity')
        if self.filled_quantity:
            object.__setattr__(self, 'average_price', decimal_value(self.average_price, 'average_price', positive=True))
        elif self.average_price is not None:
            raise ValueError('Unfilled orders have no execution price')
        if self.status == OrderStatus.FILLED and self.filled_quantity != self.request.quantity:
            raise ValueError('FILLED requires the entire requested quantity')
        if self.status == OrderStatus.PARTIALLY_FILLED and not (
            0 < self.filled_quantity < self.request.quantity and self.remaining_quantity > 0
        ):
            raise ValueError('PARTIALLY_FILLED requires filled and outstanding quantity')
        if self.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED) and self.remaining_quantity:
            raise ValueError('Terminal orders cannot have outstanding quantity')
        if self.status in (OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING) and (
            self.filled_quantity or self.released_quantity
        ):
            raise ValueError('Unfilled working orders cannot contain fills or cancellations')
        if self.status == OrderStatus.REJECTED and (self.filled_quantity or not self.reason):
            raise ValueError('REJECTED requires a reason and no fills')
        if self.status == OrderStatus.CANCELLED and not self.released_quantity:
            raise ValueError('CANCELLED requires released unfilled quantity')
        if type(self.cancel_requested) is not bool or (self.cancel_requested and not self.working):
            raise ValueError('Only unresolved orders can have a pending cancellation')
        final_quantity = self.cancel_confirmed_filled_quantity
        if final_quantity is not None:
            integer(final_quantity, 'cancel_confirmed_filled_quantity')
            if not self.filled_quantity <= final_quantity <= self.request.quantity:
                raise ValueError('Cancellation final quantity contradicts confirmed executions')
            if self.working:
                if not self.cancel_requested or self.filled_quantity >= final_quantity:
                    raise ValueError('Cancellation can remain unresolved only while fills are missing')
            elif (self.status not in (OrderStatus.CANCELLED, OrderStatus.FILLED)
                  or self.filled_quantity != final_quantity):
                raise ValueError('Terminal cancellation must reconcile its final executed quantity')

        amendment = self.paper_buy_amendment
        if amendment is not None:
            if (not isinstance(amendment, PaperBuyLimitAmendment)
                    or self.request.side != Side.BUY or self.request.kind != OrderKind.LIMIT):
                raise ValueError('Paper price amendments require a BUY limit order')
            if amendment.accepted is True and (
                not self.request.created_at <= amendment.effective_at <= self.observed_at
                or amendment.price % self.request.contract.tick_size
            ):
                raise ValueError('Confirmed amendment contradicts the order time or price grid')

    def limit_at(self, executed_at: datetime) -> Decimal | None:
        amendment = self.paper_buy_amendment
        if amendment is not None and amendment.accepted is True and executed_at >= amendment.effective_at:
            return amendment.price
        return self.request.limit_price

    @property
    def active_limit_price(self) -> Decimal | None:
        return self.limit_at(self.observed_at)

    @property
    def working(self):
        return self.status in (OrderStatus.SUBMISSION_UNKNOWN, OrderStatus.OPEN,
                               OrderStatus.TRIGGER_PENDING, OrderStatus.PARTIALLY_FILLED)


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    account_id: str
    contract: OptionContract
    side: Side
    quantity: int
    price: Decimal
    executed_at: datetime

    def __post_init__(self):
        for name in ('fill_id', 'order_id', 'account_id'):
            identifier(getattr(self, name), name)
        if not isinstance(self.contract, OptionContract) or not isinstance(self.side, Side):
            raise ValueError('Invalid fill contract or side')
        integer(self.quantity, 'quantity', positive=True)
        object.__setattr__(self, 'price', decimal_value(self.price, 'price', positive=True))
        aware(self.executed_at)


@dataclass(frozen=True)
class PositionObservation:
    contract: OptionContract
    quantity: int
    average_price: Decimal

    def __post_init__(self):
        if not isinstance(self.contract, OptionContract):
            raise ValueError('Invalid position contract')
        integer(self.quantity, 'quantity', positive=True)
        object.__setattr__(self, 'average_price', decimal_value(self.average_price, 'average_price', positive=True))


@dataclass(frozen=True)
class FundsObservation:
    cash: Decimal
    reserved: Decimal
    realized_gross_pnl: Decimal
    charges_paid: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'cash', decimal_value(self.cash, 'cash', signed=True))
        object.__setattr__(self, 'reserved', decimal_value(self.reserved, 'reserved'))
        object.__setattr__(self, 'realized_gross_pnl',
                           decimal_value(self.realized_gross_pnl, 'P&L', signed=True))
        if self.charges_paid is not None:
            object.__setattr__(self, 'charges_paid', decimal_value(self.charges_paid, 'charges_paid'))

    @property
    def available(self) -> Decimal:
        # A charged exit can use the remaining cash. Retain the signed balance
        # and any outstanding commitment while giving new buys zero capacity.
        return max(Decimal(0), self.cash - self.reserved)


@dataclass(frozen=True)
class AccountObservation:
    account_id: str
    observed_at: datetime
    positions: tuple[PositionObservation, ...]
    funds: FundsObservation

    def __post_init__(self):
        identifier(self.account_id, 'account_id')
        aware(self.observed_at)
        if not isinstance(self.positions, tuple) or not all(isinstance(p, PositionObservation) for p in self.positions):
            raise ValueError('Positions must be an immutable tuple of observations')
        if not isinstance(self.funds, FundsObservation):
            raise ValueError('Invalid funds observation')


@runtime_checkable
class ExecutionGateway(Protocol):
    @property
    def reconciliation_required(self) -> bool:
        """Completion veto independent of strategy/risk acknowledgement."""
        ...
    def preflight(self) -> None: ...
    def submit(self, request: OrderRequest) -> OrderObservation: ...
    def get_order(self, order_id: str) -> OrderObservation: ...
    def orders(self) -> tuple[OrderObservation, ...]: ...
    def fills(self) -> tuple[Fill, ...]: ...
    def cancel(self, order_id: str, at: datetime) -> OrderObservation:
        """Request cancellation; the request alone does not release quantity."""
        ...
    def account(self, at: datetime) -> AccountObservation: ...
