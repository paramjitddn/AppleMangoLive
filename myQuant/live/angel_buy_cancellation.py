"""Send cancel requests for journal-authorized Angel One orders."""
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum

from myQuant.live.angel_limit_placement import parse_angel_order_id
from myQuant.live.dispatch_timing import SdkTiming, timed_sdk_call
from myQuant.live.execution_contract import identifier
from myQuant.live.rehearsal import REHEARSAL_ORDER_REFUSAL, RehearsalOrderClient


class CancellationOutcome(str, Enum):
    ACKNOWLEDGED = 'ACKNOWLEDGED'
    REJECTED = 'REJECTED'
    UNKNOWN = 'UNKNOWN'


@dataclass(frozen=True)
class CancellationResult:
    outcome: CancellationOutcome
    error_code: str | None = None
    sdk_timing: SdkTiming | None = field(default=None, compare=False, repr=False)


# Explicit request errors. Neither error establishes the underlying order state.
_CANCEL_REJECTIONS = {'AB1008', 'AB1013'}


class AngelOrderCancellation:
    def __init__(self, client, *, account_id: str):
        identifier(account_id, 'account_id')
        self.account_id = account_id
        self._cancel_order = client.cancelOrder
        self._rehearsal = type(client) is RehearsalOrderClient

    def cancel_order(
        self, order_id: str, *, variety: str, unique_order_id: str | None = None, before_send=None,
    ) -> CancellationResult:
        if not isinstance(order_id, str) or parse_angel_order_id(order_id) != order_id:
            raise ValueError('An exact Angel One order ID is required')
        if variety not in ('NORMAL', 'STOPLOSS'):
            raise ValueError('Unsupported Angel One cancellation variety')
        if before_send is not None:
            before_send()
        return timed_sdk_call(
            self._cancel_order, lambda response: self._classify(response, order_id, unique_order_id),
            CancellationResult(CancellationOutcome.UNKNOWN), order_id, variety,
            local_rehearsal=self._rehearsal,
        )

    def _classify(self, response, order_id, unique_order_id):
        if self._rehearsal:
            return CancellationResult(CancellationOutcome.REJECTED, error_code=REHEARSAL_ORDER_REFUSAL)
        if isinstance(response, Mapping):
            status, error, data = response.get('status'), response.get('errorcode'), response.get('data')
            if status is True and error in (None, '') and isinstance(data, Mapping):
                raw_unique = data.get('uniqueorderid')
                returned_unique = parse_angel_order_id(raw_unique)
                if (parse_angel_order_id(data.get('orderid')) == order_id
                        and (raw_unique in (None, '') or (
                            returned_unique is not None and unique_order_id in (None, returned_unique)
                        ))):
                    return CancellationResult(CancellationOutcome.ACKNOWLEDGED)
            if ((status is False or status == 'false') and isinstance(error, str)
                    and error in _CANCEL_REJECTIONS and 'data' in response and data in (None, 'null')
                    and not response.get('orderid') and not response.get('uniqueorderid')):
                return CancellationResult(CancellationOutcome.REJECTED, error_code=error)
        return CancellationResult(CancellationOutcome.UNKNOWN)


class AngelBuyCancellation(AngelOrderCancellation):
    def cancel(self, order_id: str, *, unique_order_id: str | None = None) -> CancellationResult:
        return self.cancel_order(order_id, variety='NORMAL', unique_order_id=unique_order_id)
