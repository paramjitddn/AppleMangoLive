from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import cached_property
from typing import Any, Mapping, Optional

from myQuant.live.angel_limit_placement import parse_angel_order_id
from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import Side, aware, identifier


def _broker_decimal(value: object, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid broker {field}") from exc
    if not result.is_finite():
        raise ValueError(f"Invalid broker {field}")
    return result


def _broker_identifier(value: object, field: str) -> str:
    if type(value) not in (str, int):
        raise ValueError(f"Invalid broker {field}")
    result = str(value).strip()
    identifier(result, field)
    return result


def _order_quantity(row: Mapping[str, Any], field: str) -> int | None:
    try:
        quantity = _broker_decimal(row.get(field), field)
    except ValueError:
        return None
    return int(quantity) if quantity >= 0 and quantity == quantity.to_integral_value() else None


def _order_update_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return None


def _optional_order_price(value: object, field: str) -> Decimal | None:
    try:
        price = _broker_decimal(value, field)
    except ValueError:
        return None
    return price if price > 0 else None


@dataclass(frozen=True)
class BrokerNetPosition:
    symbol: str
    token: str
    exchange: str
    product: str
    net_quantity: int


@dataclass(frozen=True)
class BrokerOrderState:
    order_id: str
    status: str
    token: Optional[str]
    exchange: Optional[str]
    product: Optional[str]
    filled_quantity: Optional[int] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    order_tag: Optional[str] = None
    unique_order_id: Optional[str] = None
    quantity: Optional[int] = None
    kind: Optional[str] = None
    variety: Optional[str] = None
    validity: Optional[str] = None
    updated_at: Optional[datetime] = None
    parent_order_id: Optional[str] = None
    limit_price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None

    @property
    def terminal(self) -> bool:
        return self.status in {"COMPLETE", "COMPLETED", "CANCELLED", "REJECTED"}


@dataclass(frozen=True)
class BrokerTrade:
    order_id: str
    fill_id: str
    symbol: str
    exchange: str
    product: str
    token: Optional[str]
    side: Side
    quantity: int
    price: Decimal
    executed_at: datetime


def _read_trades(rows: Any, account_id: str, as_of: datetime) -> Optional[tuple[BrokerTrade, ...]]:
    if not isinstance(rows, tuple):
        return None
    # The SmartAPI trade book reports the current day and fill times in HH:MM:SS.
    trading_day = as_of.astimezone(IST).date()
    trades = {}
    try:
        for row in rows:
            if not isinstance(row, Mapping) or row.get("clientcode", account_id) != account_id:
                raise ValueError("Broker trade does not match the observed account")
            quantity = _broker_decimal(row["fillsize"], "fillsize")
            price = _broker_decimal(row["fillprice"], "fillprice")
            if quantity <= 0 or quantity != quantity.to_integral_value() or price <= 0:
                raise ValueError("Invalid broker trade quantity or price")
            fill_time = datetime.strptime(row["filltime"], "%H:%M:%S").time()
            token = row.get("symboltoken")  # SmartAPI can omit the token in this book.
            trade = BrokerTrade(
                _broker_identifier(row["orderid"], "orderid"),
                _broker_identifier(row["fillid"], "fillid"),
                _broker_identifier(row["tradingsymbol"], "tradingsymbol"),
                _broker_identifier(row["exchange"], "exchange"),
                _broker_identifier(row["producttype"], "producttype"),
                None if token in (None, "") else _broker_identifier(token, "symboltoken"),
                Side(row["transactiontype"]),
                int(quantity), price, datetime.combine(trading_day, fill_time, tzinfo=IST),
            )
            key = trade.order_id, trade.fill_id
            existing = trades.setdefault(key, trade)
            if existing != trade:
                raise ValueError("Conflicting details for the same broker fill")
    except (KeyError, TypeError, ValueError):
        return None
    return tuple(trades.values())


@dataclass(frozen=True)
class BrokerAccountView:
    account_id: str
    as_of: datetime
    positions: tuple[BrokerNetPosition, ...]
    orders: tuple[BrokerOrderState, ...]
    trades: Optional[tuple[BrokerTrade, ...]] = None

    @classmethod
    def from_response(cls, state: Mapping[str, Any]) -> BrokerAccountView:
        # Report the broker's signed net quantity as given. Never sum local
        # fills, truncate fractional input, or fold distinct products together.
        as_of = state["as_of"]
        aware(as_of)
        account_id = _broker_identifier(state["account_id"], "client code")
        positions, orders = [], []
        position_keys, order_ids = set(), set()
        for field in ("positions", "orders"):
            if not isinstance(state[field], tuple):
                raise ValueError(f"Invalid broker {field} observation")
            for row in state[field]:
                if not isinstance(row, Mapping) or row.get("clientcode", account_id) != account_id:
                    raise ValueError("Broker row does not match the observed account")
                if field == "positions":
                    token = _broker_identifier(row["symboltoken"], "symboltoken")
                    exchange = _broker_identifier(row["exchange"], "exchange")
                    product = _broker_identifier(row["producttype"], "producttype")
                    key = token, exchange, product
                    if key in position_keys:
                        raise ValueError("Ambiguous broker position identity")
                    position_keys.add(key)
                    quantity = _broker_decimal(row["netqty"], "netqty")
                    if quantity != quantity.to_integral_value():
                        raise ValueError("Broker netqty must be integral")
                    positions.append(BrokerNetPosition(
                        _broker_identifier(row["tradingsymbol"], "tradingsymbol"),
                        token, exchange, product, int(quantity),
                    ))
                else:
                    order_id = _broker_identifier(row["orderid"], "orderid")
                    if order_id in order_ids:
                        raise ValueError("Ambiguous broker order identity")
                    order_ids.add(order_id)
                    statuses = {
                        _broker_identifier(row[key], key).upper()
                        for key in ("status", "orderstatus") if row.get(key)
                    }
                    if len(statuses) != 1:
                        raise ValueError("Missing or conflicting broker order status")
                    # SmartAPI can omit a token on an order. Preserve the gap
                    # and keep unresolved orders visible to the admission gate.
                    orders.append(BrokerOrderState(order_id, statuses.pop(), *(
                        _broker_identifier(row[key], key) if row.get(key) not in (None, "") else None
                        for key in ("symboltoken", "exchange", "producttype")
                    ), filled_quantity=_order_quantity(row, "filledshares"),
                        symbol=row.get("tradingsymbol") or None, side=row.get("transactiontype") or None,
                        order_tag=row.get("ordertag") or None,
                        unique_order_id=parse_angel_order_id(row.get("uniqueorderid")),
                        quantity=_order_quantity(row, "quantity"),
                        kind=row.get("ordertype") or None, variety=row.get("variety") or None,
                        validity=row.get("duration") or None, updated_at=_order_update_time(row.get("updatetime")),
                        parent_order_id=parse_angel_order_id(row.get("parentorderid")),
                        limit_price=_optional_order_price(row.get("price"), "price"),
                        trigger_price=_optional_order_price(row.get("triggerprice"), "triggerprice")))
        trades = _read_trades(state.get("trades"), account_id, as_of)
        return cls(account_id, as_of, tuple(positions), tuple(orders), trades)

    def trade_reconciliation_blocker(self) -> Optional[str]:
        return self._trade_reconciliation_blocker

    @cached_property
    def _trade_reconciliation_blocker(self) -> Optional[str]:
        """Reconcile the immutable broker books once per account observation."""
        if self.trades is None:
            return "Broker trade book is unavailable or invalid"
        orders = {order.order_id: order for order in self.orders}
        position_by_symbol = {}
        for position in self.positions:
            if (position.exchange, position.product) != ("NFO", "INTRADAY"):
                continue
            if position.symbol in position_by_symbol:
                return "Broker trades and intraday positions need reconciliation"
            position_by_symbol[position.symbol] = position
        filled_by_order: dict[str, int] = {}
        intraday_net: dict[str, int] = {}
        for trade in self.trades:
            order = orders.get(trade.order_id)
            if order is None or any(
                expected is not None and observed is not None and expected != observed
                for expected, observed in (
                    (order.exchange, trade.exchange), (order.product, trade.product),
                    (order.token, trade.token), (order.symbol, trade.symbol), (order.side, trade.side.value),
                )
            ):
                return "Broker order and trade books need reconciliation"
            filled_by_order[trade.order_id] = filled_by_order.get(trade.order_id, 0) + trade.quantity
            if (trade.exchange, trade.product) == ("NFO", "INTRADAY"):
                position = position_by_symbol.get(trade.symbol)
                token = trade.token or order.token
                if position is not None and token is not None and token != position.token:
                    return "Broker trades and intraday positions need reconciliation"
                signed = trade.quantity if trade.side is Side.BUY else -trade.quantity
                intraday_net[trade.symbol] = intraday_net.get(trade.symbol, 0) + signed
        if any(order.filled_quantity != filled_by_order.get(order.order_id, 0) for order in self.orders):
            return "Broker order and trade books need reconciliation"
        if {symbol: quantity for symbol, quantity in intraday_net.items() if quantity} != {
            symbol: position.net_quantity for symbol, position in position_by_symbol.items() if position.net_quantity
        }:
            return "Broker trades and intraday positions need reconciliation"
        return None

    def completion_blockers(self) -> tuple[str, ...]:
        reasons = []
        if any(position.net_quantity != 0 for position in self.positions):
            reasons.append("Broker reports open exposure")
        if any(not order.terminal for order in self.orders):
            reasons.append("Broker reports unresolved orders")
        trade_blocker = self.trade_reconciliation_blocker()
        if trade_blocker is not None:
            reasons.append(trade_blocker)
        return tuple(reasons)


def build_source(config: Mapping[str, Any]) -> Any:
    from myQuant.live.profiles.broker_stream import BrokerStreamSource

    return BrokerStreamSource(config)


class BrokerExecutorNotEnabled:
    def preflight(self) -> None:
        raise RuntimeError(
            "STREAM_LIVE execution remains intentionally locked until the "
            "refactor is complete, tested, and explicitly approved"
        )


class BrokerAvailableCapital:
    def __init__(self, config: Mapping[str, Any]) -> None:
        if config["run_profile"] != "STREAM_LIVE":
            raise ValueError(
                "BrokerAvailableCapital requires STREAM_LIVE"
            )
        self._connection: Optional[Any] = None
        self._available_capital: Optional[Decimal] = None
        self._as_of: Optional[datetime] = None
        self._refresh_interval = float(
            config["feed_health"]["margin_refresh_interval_sec"]
        )

    def bind_connection(self, connection: Any) -> None:
        if connection is None:
            raise ValueError("Broker connection cannot be None")
        self._connection = connection

    def amount(self) -> float:
        if self._available_capital is None:
            raise RuntimeError(
                "Available Capital has not been observed by Feed Health"
            )
        return float(self._available_capital)

    def refresh(
        self,
        now: datetime,
        *,
        force: bool = False,
    ):
        from myQuant.live.runtime_composition import CapitalObservation

        if now.tzinfo is None:
            raise ValueError("Capital observation time must be timezone-aware")
        if self._connection is None:
            raise RuntimeError("Broker Available Capital is not bound to the stream session")
        if (
            not force
            and self._as_of is not None
            and (now - self._as_of).total_seconds() < self._refresh_interval
        ):
            assert self._available_capital is not None
            return CapitalObservation(self._available_capital, self._as_of)

        self._available_capital = None
        self._as_of = None
        response = self._connection.rmsLimit()
        if not isinstance(response, Mapping):
            raise RuntimeError(
                "Broker RMS funds response must be a mapping"
            )
        if response["status"] is not True:
            raise RuntimeError(
                "Broker RMS funds request failed: "
                f"{response['message']} ({response['errorcode']})"
            )
        data = response["data"]
        if not isinstance(data, Mapping):
            raise RuntimeError(
                "Broker RMS funds response is missing data"
            )
        available_capital = _broker_decimal(data["availablecash"], "availablecash")
        self._available_capital = available_capital
        self._as_of = now
        return CapitalObservation(available_capital, now)


def build_executor(config: Mapping[str, Any]) -> BrokerExecutorNotEnabled:
    return BrokerExecutorNotEnabled()


def build_capital(config: Mapping[str, Any]) -> BrokerAvailableCapital:
    return BrokerAvailableCapital(config)
