"""Offline released-stop repricing against real journal and fill reconciliation."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.live.angel_limit_modification import AngelLimitModification
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.stop_repricing import BrokerSellQuote, RepriceStatus, advance_stop_reprice
from myQuant.tests.test_live_bsl_protection import LiveBslFixture


class LiveStopRepricingFixture(LiveBslFixture):
    def setUp(self):
        super().setUp()
        self.modify_sdk = Mock()
        self.modification = AngelLimitModification(
            SimpleNamespace(modifyOrder=self.modify_sdk), account_id='CLIENT')

    def release(self, *, same_id=False, tag=None, milliseconds=1000):
        self.accept('stop-parent')
        self.step('197')
        original = self.stop_row(quantity=130)
        self.released_id = 'stop-parent' if same_id else 'stop-child'
        row = self.sell_row(tag, self.released_id, self.at)
        self.stop_parent = None if same_id else dict(original, status='complete')
        self.released = dict(row, price='187', parentorderid=None if same_id else 'stop-parent')
        self.at -= timedelta(milliseconds=1000 - milliseconds)
        self.publish_released(updatetime=original['updatetime'])
        self.assertIs(self.step('185').state, BslState.TRIGGERED)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)

    def publish_released(self, *, net=130, trades=None, **changes):
        row = dict(self.released, updatetime=self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S')) | changes
        orders = (self.entry_order, row) if self.stop_parent is None else (self.entry_order, self.stop_parent, row)
        self.publish(net=net, orders=orders, trades=self.entry_trades if trades is None else trades)

    def quote(self, bid='185', qty=65, floor='180'):
        return BrokerSellQuote(self.contract.symbol, self.contract.token, self.contract.exchange,
                               self.at, bid, qty, floor)

    def reprice(self, quote=None):
        return advance_stop_reprice(
            self.trader, self.modification, stop_intent_id='bsl-1', at=self.at,
            quote=quote, max_quote_age_seconds=2,
        )

    def pending(self):
        return self.journal.state['orders']['bsl-1']['amendments'][-1]

    def ack(self):
        self.modify_sdk.return_value = {'status': True, 'data': {'orderid': self.released_id}}


class LiveStopRepricingTests(LiveStopRepricingFixture, unittest.TestCase):
    def test_lost_ack_and_partial_fill_reconcile_then_only_reprice_same_remainder(self):
        self.place_entry()
        self.release()
        durable = []

        def send(payload):
            durable.append(json.loads(self.journal.path.read_text())['orders']['bsl-1']['amendments'][-1])
            raise TimeoutError

        self.modify_sdk.side_effect = send
        sent = self.at
        reads = self.read.call_count
        with self.assertLogs('myQuant.live', level='INFO') as logs:
            result = self.reprice(self.quote())
            self.assertEqual(self.read.call_count, reads)
            self.assertTrue(self.service._pending)
            self.assertIs(result.status, RepriceStatus.WAITING)
            self.assertIs(result.result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
            self.assertEqual(durable[0]['phase'], 'PENDING')
            self.assertIsNone(durable[0]['outcome'])
            self.journal.close()
            self.journal = self.open_journal()
            self.assertIsNone(self.journal.fault)
            fill = self.fill('stop-child', 'first-stop-fill', 'SELL', 65, sent) | {'fillprice': '187'}
            fills = (*self.entry_trades, fill)
            self.publish_released(net=65, trades=fills, filledshares='65')
            self.assertEqual(self.pending()['phase'], 'PENDING')
            self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)
            self.assertIs(self.reprice(self.quote('182')).status, RepriceStatus.WAITING)
            self.modify_sdk.assert_called_once()
            self.publish_released(net=65, trades=fills, filledshares='65', price='185')
            self.assertEqual(self.pending()['phase'], 'APPLIED')

            self.modify_sdk.side_effect = None
            self.ack()
            result = self.reprice(self.quote('182'))
            self.assertIs(result.result.outcome, PlacementOutcome.ACKNOWLEDGED)
            self.assertEqual(self.pending()['phase'], 'PENDING')
            self.assertEqual(self.modify_sdk.call_args.args[0]['quantity'], '130')
            self.assertEqual(self.modify_sdk.call_args.args[0]['orderid'], 'stop-child')
            self.assertNotIn('ordertag', self.modify_sdk.call_args.args[0])
            second_sent = self.at
            self.publish_released(net=0, trades=fills, status='complete', filledshares='130', price='182')
            self.assertTrue(self.trader.is_running)
            final = self.fill('stop-child', 'last-stop-fill', 'SELL', 65, second_sent) | {'fillprice': '182'}
            self.publish_released(net=0, trades=(*fills, final), status='complete', filledshares='130', price='182')
            self.assertFalse(self.trader.is_running)
            self.assertEqual(self.pending()['phase'], 'SETTLED')
            self.assertEqual(self.modify_sdk.call_count, 2)
        output = '\n'.join(logs.output)
        self.assertIn('bid=185 bid_qty=65 floor=180', output)
        self.assertEqual(output.count('event=fill order=stop-child fill=first-stop-fill'), 1)
        self.assertIn('from=185 to=182 total=130 remaining=65', output)
        self.assertIn('event=order_settled order=stop-child status=COMPLETE filled=130', output)

    def test_same_identity_and_broker_returned_tag_are_preserved(self):
        self.place_entry()
        self.release(same_id=True, tag='broker-tag')
        self.ack()
        self.assertIs(self.reprice(self.quote()).result.outcome, PlacementOutcome.ACKNOWLEDGED)
        payload = self.modify_sdk.call_args.args[0]
        self.assertEqual((payload['orderid'], payload['variety'], payload['ordertype'], payload['ordertag']),
                         ('stop-parent', 'NORMAL', 'LIMIT', 'broker-tag'))
        self.publish_released(price='185')
        self.assertEqual(self.pending()['phase'], 'APPLIED')

    def test_rejected_amendment_needs_broker_confirmation_and_is_not_retried(self):
        self.place_entry()
        self.release()
        self.modify_sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        self.assertIs(self.reprice(self.quote()).result.outcome, PlacementOutcome.REJECTED)
        self.assertEqual(self.pending()['phase'], 'PENDING')
        self.publish_released()
        self.assertEqual(self.pending()['phase'], 'REJECTED')
        self.at += timedelta(seconds=1)
        self.assertIs(self.reprice(self.quote()).status, RepriceStatus.BLOCKED)
        self.modify_sdk.assert_called_once()
        self.ack()
        self.assertIs(self.reprice(self.quote('184')).result.outcome, PlacementOutcome.ACKNOWLEDGED)

    def test_stale_or_invalid_bid_and_missing_price_protection_hold_existing_order(self):
        self.place_entry()
        self.release()
        base = self.quote()
        cases = (None, replace(base, as_of=self.at - timedelta(seconds=3)), replace(base, as_of=self.at + timedelta(seconds=1)),
                 replace(base, token='wrong'), replace(base, bid_quantity=0), replace(base, minimum_sell_limit=None),
                 replace(base, minimum_sell_limit='186'), replace(base, bid_price='184.99'))
        for quote in cases:
            with self.subTest(quote=quote):
                self.assertIs(self.reprice(quote).status, RepriceStatus.BLOCKED)
        self.assertIs(self.reprice(self.quote('188')).status, RepriceStatus.IDLE)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertNotIn('amendments', self.journal.state['orders']['bsl-1'])
        self.modify_sdk.assert_not_called()

    def test_shared_budget_counts_placements_before_a_stop_modification(self):
        self.place_entry()
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        for index in range(8):
            self.assertIs(self.sell(65, f'rejected-{index}').outcome, PlacementOutcome.REJECTED)
        self.release(milliseconds=100)
        self.ack()
        self.assertIs(self.reprice(self.quote()).status, RepriceStatus.THROTTLED)
        self.modify_sdk.assert_not_called()
        self.at += timedelta(seconds=1)
        self.assertIs(self.reprice(self.quote()).result.outcome, PlacementOutcome.ACKNOWLEDGED)

    def test_next_amendment_waits_for_per_order_pacing_and_durable_write(self):
        self.place_entry()
        self.release()
        self.ack()
        self.reprice(self.quote())
        self.publish_released(price='185')
        self.assertEqual(self.pending()['phase'], 'APPLIED')
        self.assertIs(self.reprice(self.quote('182')).status, RepriceStatus.THROTTLED)
        self.at += timedelta(seconds=1)
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
            self.assertIs(self.reprice(self.quote('182')).status, RepriceStatus.BLOCKED)
        self.modify_sdk.assert_called_once()
        self.journal.close()
        self.journal = self.open_journal()
        self.assertEqual(self.pending()['phase'], 'APPLIED')
        self.assertEqual(Decimal(self.pending()['to']), Decimal('185'))
