"""Translate a price-only change to Angel One's released LIMIT contract."""
from collections.abc import Mapping
from decimal import Decimal

from myQuant.live.angel_limit_placement import PlacementOutcome, PlacementResult, parse_angel_order_id
from myQuant.live.dispatch_timing import timed_sdk_call
from myQuant.live.execution_contract import identifier


class AngelLimitModification:
    def __init__(self, client, *, account_id: str):
        identifier(account_id, 'account_id')
        self.account_id = account_id
        self._modify_order = client.modifyOrder

    def modify(self, order, price: Decimal) -> PlacementResult:
        payload = {
            'orderid': order.order_id, 'variety': order.variety, 'ordertype': order.kind,
            'producttype': order.product, 'duration': order.validity, 'tradingsymbol': order.symbol,
            'symboltoken': order.token, 'exchange': order.exchange, 'quantity': str(order.quantity),
            'price': format(price, 'f'),
        }
        if order.order_tag:
            payload['ordertag'] = order.order_tag
        return timed_sdk_call(
            self._modify_order, lambda response: self._classify(response, order),
            PlacementResult(PlacementOutcome.SUBMISSION_UNKNOWN), payload,
        )

    @staticmethod
    def _classify(response, order):
        if isinstance(response, Mapping):
            status, error, data = response.get('status'), response.get('errorcode'), response.get('data')
            if status is True and error in (None, '') and isinstance(data, Mapping):
                raw_unique = data.get('uniqueorderid')
                unique = parse_angel_order_id(raw_unique)
                if (parse_angel_order_id(data.get('orderid')) == order.order_id
                        and (raw_unique in (None, '') or (
                            unique is not None and order.unique_order_id in (None, unique)
                        ))):
                    return PlacementResult(PlacementOutcome.ACKNOWLEDGED, order_id=order.order_id)
            if ((status is False or status == 'false') and error in ('AB1008', 'AB1013')
                    and 'data' in response and data in (None, 'null')
                    and not response.get('orderid') and not response.get('uniqueorderid')):
                return PlacementResult(PlacementOutcome.REJECTED, error_code=error)
        return PlacementResult(PlacementOutcome.SUBMISSION_UNKNOWN)
