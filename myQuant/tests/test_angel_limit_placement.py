"""Offline contract tests for one Angel One LIMIT placement attempt."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import Mock, patch

from myQuant.live.angel_limit_placement import AngelLimitPlacement, PlacementOutcome
from myQuant.live.execution_contract import OrderKind, Side
from myQuant.tests.test_execution_contract import AT, contract, request


class AngelLimitPlacementTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=["placeOrderFullResponse"])
        self.client.placeOrderFullResponse.return_value = {
            "status": True, "errorcode": "", "data": {
                "script": contract().symbol, "orderid": "261104000000101",
                "uniqueorderid": "test-unique-id",
            },
        }
        self.adapter = AngelLimitPlacement(self.client, account_id="PAPER", contract=contract())
        guard = patch("socket.socket.connect", side_effect=AssertionError("Placement test must stay offline"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_maps_a_nifty_limit_buy_to_one_exact_placement(self):
        order = request(limit_price=Decimal("199.95"), tag="trade-entry")
        result = self.adapter.place(order, at=AT)
        self.client.placeOrderFullResponse.assert_called_once_with({
            "variety": "NORMAL", "ordertype": "LIMIT", "producttype": "INTRADAY",
            "duration": "DAY", "tradingsymbol": order.contract.symbol, "symboltoken": "12345",
            "exchange": "NFO", "transactiontype": "BUY", "quantity": "130",
            "price": "199.95", "ordertag": "trade-entry",
        })
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(result.order_id, "261104000000101")
        self.assertEqual(result.unique_order_id, "test-unique-id")

    def test_maps_a_limit_sell_without_an_optional_tag(self):
        selected = contract(symbol="NIFTY10NOV2624000PE", token="56789")
        adapter = AngelLimitPlacement(self.client, account_id="PAPER", contract=selected)
        self.client.placeOrderFullResponse.return_value = {
            "status": True, "errorcode": "", "data": {"orderid": 261104000000102},
        }
        order = request(contract=selected, side=Side.SELL, quantity=65, limit_price=Decimal("2E+2"))
        result = adapter.place(order, at=AT)
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(result.order_id, "261104000000102")
        self.assertIsNone(result.unique_order_id)
        self.client.placeOrderFullResponse.assert_called_once_with({
            "variety": "NORMAL", "ordertype": "LIMIT", "producttype": "INTRADAY",
            "duration": "DAY", "tradingsymbol": selected.symbol, "symboltoken": "56789",
            "exchange": "NFO", "transactiontype": "SELL", "quantity": "65", "price": "200",
        })

    def test_local_validation_does_not_dispatch(self):
        for changes, reason in (
            ({"account_id": "OTHER"}, "authorized account"),
            ({"contract": contract(token="67890")}, "selected contract"),
            ({"quantity": 66}, "whole number"),
            ({"quantity": 1365}, "freeze limit"),
            ({"limit_price": Decimal("200.01")}, "tick size"),
            ({"validity": "IOC"}, "DAY"),
            ({"product": "CARRYFORWARD"}, "INTRADAY"),
            ({"tag": "a" * 20}, "20 ASCII"),
            ({"kind": OrderKind.MARKET}, "regular LIMIT"),
            ({"kind": OrderKind.STOP_LIMIT, "trigger_price": Decimal("200")}, "regular LIMIT"),
        ):
            with self.subTest(changes=changes):
                outcome = self.adapter.place(request(**changes), at=AT)
                self.assertIs(outcome.outcome, PlacementOutcome.NOT_SENT)
                self.assertIn(reason, outcome.reason)
                self.assertIsNone(outcome.order_id)
        self.client.placeOrderFullResponse.assert_not_called()

    def test_dispatch_time_controls_cutoff_and_prevents_amo(self):
        cutoff = AT.replace(hour=9, minute=50)  # 15:20 IST
        order = request(created_at=cutoff - timedelta(seconds=1))
        self.assertIn("cutoff", self.adapter.place(order, at=cutoff).reason)
        self.assertIn("normal NFO session", self.adapter.place(
            replace(order, side=Side.SELL), at=AT.replace(hour=10, minute=10),
        ).reason)
        self.assertIn("different trading date", self.adapter.place(order, at=cutoff + timedelta(days=1)).reason)
        self.assertIn("predates", self.adapter.place(order, at=cutoff - timedelta(seconds=2)).reason)
        self.assertIs(self.adapter.place(order, at=cutoff.replace(tzinfo=None)).outcome, PlacementOutcome.NOT_SENT)
        self.client.placeOrderFullResponse.assert_not_called()

    def test_documents_broker_validation_rejection_without_echoing_raw_details(self):
        for status, data in ((False, None), ("false", "null")):
            with self.subTest(status=status):
                self.client.placeOrderFullResponse.reset_mock()
                self.client.placeOrderFullResponse.return_value = {
                    "status": status, "errorcode": "AB1009", "data": data,
                    "message": "raw response could contain private broker details",
                }
                result = self.adapter.place(request(), at=AT)
                self.assertIs(result.outcome, PlacementOutcome.REJECTED)
                self.assertEqual(result.error_code, "AB1009")
                self.assertIn("symbol", result.reason)
                self.assertNotIn("private broker details", repr(result))
                self.assertIsNone(result.order_id)
                self.client.placeOrderFullResponse.assert_called_once()

    def test_uncertain_broker_responses_get_one_attempt(self):
        for body in (
            None,
            "HTML error",
            {"status": True, "data": None},
            {"status": True, "data": {}},
            {"status": True, "data": {"orderid": False}},
            {"status": True, "data": {"orderid": "000"}},
            {"status": True, "data": {"orderid": "null"}},
            {"status": True, "data": {"uniqueorderid": "test-unique-id"}},
            {"status": True, "errorcode": "AB2001", "data": {"orderid": "123"}},
            {"status": True, "data": {"orderid": "123", "script": "ANOTHER-SYMBOL"}},
            {"status": "true", "data": {"orderid": "123"}},
            {"status": False, "errorcode": "AB2001", "data": None},
            {"status": False, "errorcode": "AB1009", "data": {"orderid": "123"}},
            {"status": False, "errorcode": "AB1009"},
        ):
            with self.subTest(body=body):
                self.client.placeOrderFullResponse.reset_mock()
                self.client.placeOrderFullResponse.return_value = body
                result = self.adapter.place(request(), at=AT)
                self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
                self.assertIsNone(result.order_id)
                self.client.placeOrderFullResponse.assert_called_once()

    def test_timeout_does_not_retry_or_echo_transport_details(self):
        self.client.placeOrderFullResponse.side_effect = TimeoutError("private request headers")
        result = self.adapter.place(request(), at=AT)
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.assertNotIn("private request headers", repr(result))
        self.client.placeOrderFullResponse.assert_called_once()
