"""Drive released-stop amendments through the actual offline engine."""
from datetime import timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock

from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.trader import OperatorEngineEvent
from myQuant.tests.test_live_engine_tp1 import INITIAL, LiveEngineTp1Fixture


class LiveEngineStopRepriceFixture(LiveEngineTp1Fixture):
    automatic_flatten = True
    protective_modification_unavailable = None

    def setUp(self):
        self.modify_sdk = Mock()
        self.price_floor = Mock(return_value='180')
        super().setUp()

    def reattach(self, gap='1'):
        self.client.modifyOrder = self.modify_sdk
        super().reattach(gap, protective_price_floor=self.price_floor,
                         protective_modification_unavailable=self.protective_modification_unavailable)

    @property
    def attempts(self):
        return self.journal.state['orders'][INITIAL].get('amendments', [])

    def release_stop(self, *, same_id=False, filled=65):
        self.released_id = 'stop-parent' if same_id else 'stop-child'
        tag = 'broker-tag' if same_id else None
        self.released = self.sell_row(tag, self.released_id, self.at, filled=filled) | {'price': '187.00'}
        if same_id:
            self.stop = self.released
        else:
            self.stop['status'] = 'complete'
            self.released['parentorderid'] = 'stop-parent'
        self.released_fills = ((self.fill(self.released_id, 'first-stop-fill', 'SELL', filled, self.at)
                                | {'fillprice': '187.00'}),) if filled else ()
        self.modify_sdk.return_value = {'status': True, 'data': {'orderid': self.released_id}}
        self.publish_release()

    def publish_release(self, **changes):
        self.released.update(updatetime=self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'), **changes)
        extra = () if self.released_id == 'stop-parent' else (self.released,)
        self.snapshot(*extra, net=130 - int(self.released['filledshares']), fills=self.released_fills)

    def assert_unchanged_sell_slot(self):
        self.assertEqual(self.sdk.call_count, 2)
        self.assertNotIn('BUY:entry:flatten', self.journal.state['orders'])


class LiveEngineStopRepriceTests(LiveEngineStopRepriceFixture, unittest.TestCase):
    def test_partial_stop_child_is_modified_in_place_after_the_journal_reserves_it(self):
        self.arm_initial()
        self.release_stop()
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.modify_sdk.assert_not_called()
        acknowledged = self.modify_sdk.return_value

        def send(payload):
            attempt = json.loads(self.journal.path.read_text())['orders'][INITIAL]['amendments'][-1]
            self.assertEqual((attempt['phase'], attempt['outcome']), ('PENDING', None))
            return acknowledged

        self.modify_sdk.side_effect = send
        with self.assertLogs('myQuant.live', 'INFO') as logs:
            self.tick(bid=18200)
            payload = self.modify_sdk.call_args.args[0]
            self.assertEqual((payload['orderid'], payload['variety'], payload['ordertype'], payload['quantity'],
                              Decimal(payload['price'])),
                             ('stop-child', 'NORMAL', 'LIMIT', '130', Decimal('182')))
            self.assertNotIn('ordertag', payload)
            self.assertEqual(self.attempts[-1]['phase'], 'PENDING')
            self.assertTrue(self.service._pending)
            self.publish_release(price='182.00')
        self.assertEqual(self.attempts[-1]['phase'], 'APPLIED')
        output = '\n'.join(logs.output)
        self.assertIn('from=187 to=182 total=130 remaining=65', output)
        self.assertIn('event=broker_price order=stop-child phase=APPLIED', output)
        self.assert_unchanged_sell_slot()
        self.cancel.assert_not_called()

    def test_unknown_modify_acknowledgement_and_original_sell_slot_survive_reopen(self):
        self.arm_initial()
        self.release_stop()
        self.modify_sdk.side_effect = TimeoutError
        self.tick(bid=18500)
        saved = self.attempts[-1]
        self.assertEqual((saved['phase'], saved['outcome']), ('PENDING', 'SUBMISSION_UNKNOWN'))
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()
        self.tick(bid=18200)
        self.publish_release()
        self.assertEqual(self.attempts, [saved])
        self.modify_sdk.assert_called_once()
        self.modify_sdk.side_effect = None
        self.tick(bid=18500)
        self.publish_release(price='185.00')
        self.assertEqual(self.attempts[-1]['phase'], 'APPLIED')
        self.tick(bid=18200)
        self.assertEqual(self.modify_sdk.call_count, 2)
        self.assertEqual(self.modify_sdk.call_args.args[0]['orderid'], 'stop-child')
        self.assert_unchanged_sell_slot()
        self.cancel.assert_not_called()

    def test_flatness_waits_for_the_final_fill_and_settles_the_pending_amendment(self):
        self.arm_initial()
        self.release_stop()
        self.tick(bid=18200)
        self.publish_release(status='complete', filledshares='130', price='182.00')
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.attempts[-1]['phase'], 'PENDING')
        final = self.fill('stop-child', 'last-stop-fill', 'SELL', 65, self.at) | {'fillprice': '182.00'}
        self.released_fills = (*self.released_fills, final)
        self.publish_release()
        self.assertEqual(self.attempts[-1]['phase'], 'SETTLED')
        self.assertFalse(self.trader.is_running)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.modify_sdk.assert_called_once()
        self.assert_unchanged_sell_slot()
        self.cancel.assert_not_called()

    def test_missing_floor_below_floor_and_stale_bid_hold_the_working_stop(self):
        self.arm_initial()
        self.release_stop()
        with self.assertLogs('myQuant.live.stop_repricing', 'WARNING') as holds:
            self.price_floor.return_value = None
            self.tick(bid=18200)
            self.price_floor.return_value = '184'
            self.tick(bid=18200)
            self.price_floor.return_value = '180'
            self.at += timedelta(seconds=3)
            self.publish_release()
        output = '\n'.join(holds.output)
        self.assertIn('Verified sell price-protection floor unavailable', output)
        self.assertIn('Executable bid is below the supplied price-protection floor', output)
        self.assertIn('Executable bid unavailable', output)
        self.assertEqual(self.attempts, [])
        self.modify_sdk.assert_not_called()
        self.assert_unchanged_sell_slot()
        self.cancel.assert_not_called()
        self.tick(bid=18200)
        evidence_quote = self.price_floor.call_args.args[0]
        self.assertEqual((evidence_quote.token, evidence_quote.as_of, evidence_quote.bid_price),
                         (self.contract.token, self.at, Decimal('182')))
        self.modify_sdk.assert_called_once()

    def test_original_id_and_broker_tag_are_kept_when_stop_releases_in_place(self):
        self.arm_initial()
        self.tick(bid=18200)
        self.modify_sdk.assert_not_called()
        self.release_stop(same_id=True, filled=0)
        self.modify_sdk.assert_called_once()
        payload = self.modify_sdk.call_args.args[0]
        self.assertEqual((payload['orderid'], payload['ordertag']), ('stop-parent', 'broker-tag'))
        self.assert_unchanged_sell_slot()
        self.cancel.assert_not_called()

    def test_same_order_cancellation_must_remain_unresolved_without_a_modify(self):
        self.arm_initial()
        self.trader._engine_events.put(OperatorEngineEvent(command='STOP', reason='Operator Stop'))
        self.drain()
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.release_stop(same_id=True, filled=0)
        with self.assertLogs('myQuant.live.stop_repricing', 'WARNING') as holds:
            self.tick(bid=18200)
        self.assertIn('Protective LIMIT has an unresolved cancellation', '\n'.join(holds.output))
        self.assertFalse(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(self.attempts, [])
        self.modify_sdk.assert_not_called()
        self.assert_unchanged_sell_slot()
