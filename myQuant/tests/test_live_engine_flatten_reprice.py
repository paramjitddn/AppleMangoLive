"""Exercise in-place amendments of the directly submitted protective LIMIT."""
from datetime import timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock

from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.tests.test_live_engine_flatten import FLATTEN, LiveEngineFlattenFixture


class LiveEngineFlattenRepriceTests(LiveEngineFlattenFixture, unittest.TestCase):
    def setUp(self):
        self.modify_sdk = Mock(return_value={'status': True, 'data': {'orderid': 'flatten-order'}})
        self.price_floor = Mock(return_value='172')
        self.protective_modification_unavailable = Mock(return_value=False)
        super().setUp()

    def reattach(self, gap='1'):
        self.client.modifyOrder = self.modify_sdk
        super().reattach(gap, protective_price_floor=self.price_floor,
                         protective_modification_unavailable=self.protective_modification_unavailable)

    @property
    def amendments(self):
        return self.journal.state['orders'][FLATTEN].get('amendments', [])

    def open_partial_flatten(self):
        self.buy_unarmed()
        self.tick(bid=18000)
        self.working_exit = self.assert_flatten_order(130, '180', filled=65)
        self.sell_fills = (self.fill('flatten-order', 'first', 'SELL', 65, self.at) | {'fillprice': '180'},)
        self.publish_exit()
        self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)
        self.modify_sdk.assert_not_called()

    def publish_exit(self, *, net=65, **changes):
        row = self.working_exit | {
            'updatetime': self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'),
        } | changes
        self.publish(net=net, orders=(self.entry, row), trades=(*self.buy_fills, *self.sell_fills))

    def assert_no_replacement(self):
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()
        self.assertEqual(set(self.journal.state['orders']), {'BUY:entry', FLATTEN})

    def test_partial_flatten_amends_same_sell_and_keeps_the_original_total_quantity(self):
        self.open_partial_flatten()
        acknowledged = self.modify_sdk.return_value

        def send(payload):
            durable = json.loads(self.journal.path.read_text())['orders'][FLATTEN]['amendments'][-1]
            self.assertEqual((durable['phase'], durable['outcome']), ('PENDING', None))
            return acknowledged

        self.modify_sdk.side_effect = send
        with self.assertLogs('myQuant.live', 'INFO') as logs:
            self.tick(bid=17400)
            payload = self.modify_sdk.call_args.args[0]
            self.assertEqual((payload['orderid'], payload['ordertype'], payload['variety'], payload['quantity']),
                             ('flatten-order', 'LIMIT', 'NORMAL', '130'))
            self.assertEqual(Decimal(payload['price']), Decimal('174'))
            self.assertEqual(payload['ordertag'], self.working_exit['ordertag'])
            self.assertEqual(self.amendments[-1]['phase'], 'PENDING')
            self.assertTrue(self.service._pending)
            self.publish_exit(price='174')
            self.assertEqual(self.amendments[-1]['phase'], 'APPLIED')
        output = '\n'.join(logs.output)
        self.assertIn('from=180 to=174 total=130 remaining=65', output)
        self.assertIn('event=broker_price order=flatten-order phase=APPLIED', output)
        self.assert_no_replacement()

    def test_timed_out_amendment_survives_reopen_and_needs_exact_price_evidence(self):
        self.open_partial_flatten()
        self.modify_sdk.side_effect = TimeoutError
        self.tick(bid=17400)
        saved = self.amendments[-1]
        self.assertEqual((saved['phase'], saved['outcome']), ('PENDING', 'SUBMISSION_UNKNOWN'))
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()
        self.tick(bid=17300)
        self.publish_exit()
        self.publish_exit(price='174', ordertag='wrong-tag')
        self.assertEqual(self.amendments, [saved])
        self.modify_sdk.assert_called_once()
        self.modify_sdk.side_effect = None
        self.tick(bid=17400)
        self.publish_exit(price='174')
        self.assertEqual(self.amendments[-1]['phase'], 'APPLIED')
        self.tick(bid=17300)
        self.assertEqual(self.modify_sdk.call_count, 2)
        self.assertEqual(self.modify_sdk.call_args.args[0]['orderid'], 'flatten-order')
        self.assert_no_replacement()

    def test_final_fill_at_amended_price_closes_pending_amendment_and_flatten(self):
        self.open_partial_flatten()
        self.tick(bid=17400)
        self.publish_exit(net=0, status='complete', price='174', filledshares='130')
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.amendments[-1]['phase'], 'PENDING')
        self.sell_fills += (self.fill('flatten-order', 'last', 'SELL', 65, self.at) | {'fillprice': '174'},)
        self.publish_exit(net=0, status='complete', price='174', filledshares='130')
        self.assertEqual(self.amendments[-1]['phase'], 'SETTLED')
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertFalse(self.trader.is_running)
        self.assert_no_replacement()
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.amendments[-1]['phase'], 'SETTLED')

    def test_missing_floor_below_floor_and_stale_bid_keep_original_limit(self):
        self.open_partial_flatten()
        with self.assertLogs('myQuant.live.stop_repricing', 'WARNING') as holds:
            self.price_floor.return_value = None
            self.tick(bid=17400)
            self.price_floor.return_value = '176'
            self.tick(bid=17400)
            self.at += timedelta(seconds=3)
            self.price_floor.return_value = '172'
            self.publish_exit()
        output = '\n'.join(holds.output)
        self.assertIn('Verified sell price-protection floor unavailable', output)
        self.assertIn('Executable bid is below the supplied price-protection floor', output)
        self.assertIn('Executable bid unavailable', output)
        self.assertEqual(self.amendments, [])
        self.modify_sdk.assert_not_called()
        self.assert_no_replacement()

    def test_contradictory_order_tag_or_quantity_holds_the_sell(self):
        self.open_partial_flatten()
        with self.assertLogs('myQuant.live.stop_repricing', 'WARNING') as holds:
            self.publish_exit(ordertag='wrong-tag')
            self.tick(bid=17400)
            self.assertEqual(self.amendments, [])
            self.publish_exit(quantity='195')
            self.tick(bid=17400)
        self.assertIn('Broker has not verified the working protective LIMIT', '\n'.join(holds.output))
        self.assertEqual(self.amendments, [])
        self.modify_sdk.assert_not_called()
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assert_no_replacement()

    def test_confirmed_rejection_leaves_original_order_working(self):
        self.open_partial_flatten()
        self.modify_sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        self.tick(bid=17400)
        self.assertEqual(self.amendments[-1]['phase'], 'PENDING')
        self.publish_exit()
        self.assertEqual(self.amendments[-1]['phase'], 'REJECTED')
        self.tick(bid=17400)
        self.modify_sdk.assert_called_once()
        self.assertEqual(self.journal.state['orders'][FLATTEN]['phase'], 'ACKNOWLEDGED')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        order, rejected = self.protective_modification_unavailable.call_args.args
        self.assertEqual((order.order_id, rejected['phase']), ('flatten-order', 'REJECTED'))
        self.assert_no_replacement()
