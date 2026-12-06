"""Translate one validated NIFTY LIMIT request to the SmartAPI placement contract."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, DecimalException
from enum import Enum
import re

from myQuant.live.angel_policy import IST, validate_order, validate_stop_limit_gap
from myQuant.live.dispatch_timing import SdkTiming, timed_sdk_call
from myQuant.live.execution_contract import OptionContract, OrderKind, OrderRequest, aware, identifier
from myQuant.live.rehearsal import REHEARSAL_ORDER_REFUSAL, RehearsalOrderClient


class PlacementOutcome(str, Enum):
    NOT_SENT = "NOT_SENT"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    REJECTED = "REJECTED"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"


@dataclass(frozen=True)
class PlacementResult:
    """Submission evidence. Broker account reads establish order status and fills."""

    outcome: PlacementOutcome
    order_id: str | None = None
    unique_order_id: str | None = None
    error_code: str | None = None
    reason: str = ""
    sdk_timing: SdkTiming | None = field(default=None, compare=False, repr=False)


# These documented errors describe explicit validation rejections. General
# server errors can leave the result of a placement attempt unresolved.
_VALIDATION_REJECTIONS = {
    "AB1006": "Trading is blocked for this Angel One account",
    "AB1008": "Angel One rejected the order variety",
    "AB1009": "Angel One could not find the order symbol",
    "AB1012": "Angel One rejected the product type",
    "AB4008": "Angel One rejected the order tag length",
}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def parse_angel_order_id(value: object) -> str | None:
    if type(value) is int:
        return str(value) if value > 0 else None
    if (not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
            or value.casefold() in {"null", "none", "undefined", "true", "false"}
            or (value.isdigit() and not value.strip("0"))):
        return None
    return value


class AngelLimitPlacement:
    """The caller owns admission, intent persistence and submission scheduling."""

    def __init__(self, client, *, account_id: str, contract: OptionContract):
        identifier(account_id, "account_id")
        if not isinstance(contract, OptionContract):
            raise ValueError("A selected option contract is required")
        self._place_order = client.placeOrderFullResponse
        self._rehearsal = type(client) is RehearsalOrderClient
        self._account_id = account_id
        self._contract = contract

    def place(
        self, request: OrderRequest, *, at: datetime, before_send: Callable[[], None] | None = None,
    ) -> PlacementResult:
        return self._place(request, at=at, before_send=before_send, kind=OrderKind.LIMIT)

    def place_protection(
        self, request: OrderRequest, *, at: datetime, before_send: Callable[[], None] | None = None,
    ) -> PlacementResult:
        return self._place(request, at=at, before_send=before_send, kind=OrderKind.STOP_LIMIT)

    def _place(
        self, request: OrderRequest, *, at: datetime, before_send: Callable[[], None] | None, kind: OrderKind,
    ) -> PlacementResult:
        try:
            if not isinstance(request, OrderRequest):
                raise ValueError("Expected an OrderRequest")
            if request.account_id != self._account_id:
                raise ValueError("Order account differs from the authorized account")
            if request.contract != self._contract:
                raise ValueError("Order contract differs from the selected contract")
            if request.kind is not kind:
                raise ValueError("Only regular LIMIT placement is enabled" if kind is OrderKind.LIMIT
                                 else "Protective placement requires a SELL stop-limit")
            aware(at)
            if at < request.created_at:
                raise ValueError("Dispatch time predates the order intent")
            if at.astimezone(IST).date() != request.created_at.astimezone(IST).date():
                raise ValueError("DAY order intent belongs to a different trading date")
            validate_order(replace(request, created_at=at))
            if kind is OrderKind.STOP_LIMIT:
                validate_stop_limit_gap(request.trigger_price, request.limit_price)
        except ValueError as exc:
            return PlacementResult(PlacementOutcome.NOT_SENT, reason=str(exc))
        except (DecimalException, OverflowError):
            return PlacementResult(PlacementOutcome.NOT_SENT, reason="Invalid order price or dispatch time")

        payload = {
            "variety": "STOPLOSS" if kind is OrderKind.STOP_LIMIT else "NORMAL",
            "ordertype": request.kind.value,
            "producttype": request.product,
            "duration": request.validity,
            "tradingsymbol": request.contract.symbol,
            "symboltoken": request.contract.token,
            "exchange": request.contract.exchange,
            "transactiontype": request.side.value,
            "quantity": str(request.quantity),
            "price": format(request.limit_price, "f"),
        }
        if kind is OrderKind.STOP_LIMIT:
            payload["triggerprice"] = format(request.trigger_price, "f")
        if request.tag:
            payload["ordertag"] = request.tag

        # An admission or journal failure here proves that no SDK call occurred.
        if before_send is not None:
            before_send()
        return timed_sdk_call(
            self._place_order, lambda response: self._classify(response, request.contract.symbol),
            PlacementResult(PlacementOutcome.SUBMISSION_UNKNOWN,
                            reason="SmartAPI placement returned no verifiable response"),
            payload, local_rehearsal=self._rehearsal,
        )

    def _classify(self, response, symbol):
        if self._rehearsal:
            return PlacementResult(PlacementOutcome.REJECTED, error_code=REHEARSAL_ORDER_REFUSAL,
                                   reason="Rehearsal order was blocked locally")
        if isinstance(response, Mapping):
            status, error, data = response.get("status"), response.get("errorcode"), response.get("data")
            if status is True and error in (None, "") and isinstance(data, Mapping):
                order_id = parse_angel_order_id(data.get("orderid"))
                if order_id is not None and data.get("script") in (None, "", symbol):
                    return PlacementResult(
                        PlacementOutcome.ACKNOWLEDGED, order_id=order_id,
                        unique_order_id=parse_angel_order_id(data.get("uniqueorderid")),
                    )
            if ((status is False or status == "false") and isinstance(error, str)
                    and error in _VALIDATION_REJECTIONS and "data" in response
                    and data in (None, "null") and not response.get("orderid")
                    and not response.get("uniqueorderid")):
                return PlacementResult(PlacementOutcome.REJECTED, error_code=error,
                                       reason=_VALIDATION_REJECTIONS[error])
        return PlacementResult(PlacementOutcome.SUBMISSION_UNKNOWN,
                               reason="SmartAPI response did not establish an acknowledgement or rejection")
