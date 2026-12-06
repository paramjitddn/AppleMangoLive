"""Drive released-stop cancellation and replacement through engine events."""
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock

from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.execution_journal import JournalError
from myQuant.tests.test_live_engine_stop_reprice import INITIAL, LiveEngineStopRepriceFixture


REPLACEMENT = f'{INITIAL}:replacement'


class LiveEngineStopReplacementTests(LiveEngineStopRepriceFixture, unittest.TestCase):
    def setUp(self):
        self.protective_modification_unavailable = Mock(return_value=False)
        super().setUp()
        self.arm_initial(additional_ids={REPLACEMENT: 'replacement-order'})
        self.release_stop(filled=0)

    @property
    def plan(self):
        return self.journal.state['orders'][INITIAL].get('replacement')

    def confirm_rejected_modify(self):
        self.modify_sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        self.tick(bid=18500)
        self.assertEqual(self.attempts[-1]['phase'], 'PENDING')
        self.publish_release()
        self.assertEqual(self.attempts[-1]['phase'], 'REJECTED')
        self.assertIsNone(self.plan)

    def approve_and_start_cancel(self):
        self.protective_modification_unavailable.return_value = True
        self.tick(bid=18200)
        self.assertEqual(self.plan['intent_id'], REPLACEMENT)
        self.assertIsNone(self.plan['settled_at'])
        self.cancel.assert_called_once_with('stop-child', 'NORMAL')

    def reopen(self):
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        generation = self.trader.source.connection_generation + 1
        self.trader.source.connection_generation = generation
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': generation})
        self.drain()

    def test_late_fill_and_post_cancel_quote_limit_replacement_to_exact_remainder(self):
        self.confirm_rejected_modify()
        response = self.cancel.side_effect

        def cancel(order_id, variety):
            disk = json.loads(self.journal.path.read_text())
            self.assertEqual(disk['orders'][INITIAL]['replacement']['intent_id'], REPLACEMENT)
            self.assertEqual(disk['cancellations'][order_id]['outcome'], 'UNKNOWN')
            return response(order_id, variety)

        self.cancel.side_effect = cancel
        self.approve_and_start_cancel()
        row, rejected = self.protective_modification_unavailable.call_args.args
        self.assertEqual((row.order_id, rejected['order_id'], rejected['phase']),
                         ('stop-child', 'stop-child', 'REJECTED'))
        self.assert_unchanged_sell_slot()
        late_fill = self.fill('stop-child', 'late-stop', 'SELL', 65, self.at) | {'fillprice': '187'}
        self.publish_release(status='cancelled', filledshares='65')
        self.assertIsNone(self.plan['settled_at'])
        self.tick(bid=18300)
        self.released_fills = (late_fill,)
        with self.assertLogs('myQuant.live.stop_replacement', 'WARNING') as logs:
            self.publish_release()
        self.assertIn('Executable bid predates broker settlement', '\n'.join(logs.output))
        self.assertEqual(self.plan['settled_at'], self.at.isoformat())
        self.assert_unchanged_sell_slot()
        with self.assertRaisesRegex(JournalError, 'Protective replacement owns the SELL slot'):
            self.sell(65, 'competing-flatten')
        self.assert_unchanged_sell_slot()

        self.tick(bid=18100)
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['transactiontype'], payload['ordertype'], payload['variety'],
                          payload['quantity'], Decimal(payload['price'])),
                         ('SELL', 'LIMIT', 'NORMAL', '65', Decimal('181')))
        self.assertTrue(self.service._pending)
        self.assertEqual(self.sdk.call_count, 3)
        self.assertNotIn('BUY:entry:flatten', self.journal.state['orders'])
        self.cancel.assert_called_once_with('stop-child', 'NORMAL')
        self.modify_sdk.assert_called_once()
        final = self.fill('replacement-order', 'replacement-fill', 'SELL', 65, self.at) | {'fillprice': '181'}
        new = self.sell_row(payload['ordertag'], 'replacement-order', self.at, quantity=65,
                            filled=65, status='complete') | {'price': '181'}
        self.snapshot(self.released, new, net=0, fills=(late_fill, final))
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertIsNone(self.journal.state['flatten'])

    def test_full_fill_during_cancel_never_places_a_replacement(self):
        self.confirm_rejected_modify()
        self.approve_and_start_cancel()
        self.publish_release(status='complete', filledshares='130')
        self.assertTrue(self.trader.is_running)
        self.assertIsNone(self.plan['settled_at'])
        self.released_fills = (self.fill('stop-child', 'stop-full', 'SELL', 130, self.at)
                               | {'fillprice': '187'},)
        self.publish_release()
        self.assertIsNotNone(self.plan['settled_at'])
        self.assert_unchanged_sell_slot()
        self.assertNotIn(REPLACEMENT, self.journal.state['orders'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertFalse(self.trader.is_running)

    def test_cancel_and_replacement_timeouts_keep_the_same_owner_across_restarts(self):
        self.confirm_rejected_modify()
        self.cancel.side_effect = TimeoutError
        self.approve_and_start_cancel()
        self.assertEqual(self.journal.state['cancellations']['stop-child']['outcome'], 'UNKNOWN')
        before = self.plan
        evidence = self.protective_modification_unavailable
        self.protective_modification_unavailable = None
        self.reopen()
        self.tick(bid=18200)
        self.publish_release()
        self.assertEqual(self.plan, before)
        self.cancel.assert_called_once_with('stop-child', 'NORMAL')
        self.assert_unchanged_sell_slot()

        self.publish_release(status='cancelled')
        self.sdk.side_effect = TimeoutError
        self.tick(bid=18100)
        self.assertEqual(self.journal.state['orders'][REPLACEMENT]['phase'], 'UNKNOWN')
        payload = self.sdk.call_args.args[0]
        submitted = self.at
        self.reopen()
        self.tick(bid=18000)
        self.publish_release()
        self.assertEqual(self.sdk.call_count, 3)
        row = self.sell_row(payload['ordertag'], 'recovered-replacement', submitted) | {'price': '181'}
        self.snapshot(self.released, row)
        self.assertEqual(self.journal.state['orders'][REPLACEMENT]['order_id'], 'recovered-replacement')
        self.assertNotIn('BUY:entry:flatten', self.journal.state['orders'])
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.cancel.assert_called_once_with('stop-child', 'NORMAL')
        self.modify_sdk.assert_called_once()
        self.assertEqual(self.sdk.call_count, 3)
        evidence.assert_called()

    def test_unknown_modify_cannot_consult_refusal_evidence_or_cancel(self):
        self.modify_sdk.side_effect = TimeoutError
        self.protective_modification_unavailable.return_value = True
        self.tick(bid=18500)
        self.publish_release()
        self.tick(bid=18200)
        self.assertEqual((self.attempts[-1]['phase'], self.attempts[-1]['outcome']),
                         ('PENDING', 'SUBMISSION_UNKNOWN'))
        self.protective_modification_unavailable.assert_not_called()
        self.cancel.assert_not_called()
        self.assertIsNone(self.plan)
        self.assert_unchanged_sell_slot()

    def test_confirmed_refusal_still_requires_a_usable_bid_before_cancellation(self):
        self.confirm_rejected_modify()
        self.cancel.assert_not_called()
        self.protective_modification_unavailable.return_value = True
        self.price_floor.return_value = '184'
        self.tick(bid=18200)
        self.price_floor.return_value = None
        self.tick(bid=18200)
        self.assertIsNone(self.plan)
        self.cancel.assert_not_called()
        self.modify_sdk.assert_called_once()
        self.assert_unchanged_sell_slot()

    def test_rejected_cancel_keeps_old_sell_working_for_operator_review(self):
        self.confirm_rejected_modify()
        self.cancel.side_effect = None
        self.cancel.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        with self.assertLogs('myQuant.live.stop_replacement', 'WARNING') as logs:
            self.approve_and_start_cancel()
            self.publish_release()
        self.assertIn('Cancellation was rejected and the old SELL still owns the slot', '\n'.join(logs.output))
        self.assertIsNone(self.plan['settled_at'])
        self.assertFalse(self.journal.state['cancellations']['stop-child']['resolved'])
        self.cancel.assert_called_once_with('stop-child', 'NORMAL')
        self.assert_unchanged_sell_slot()

    def test_terminal_replacement_keeps_flatten_open_without_a_second_sell(self):
        self.confirm_rejected_modify()
        self.approve_and_start_cancel()
        self.publish_release(status='cancelled')
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        with self.assertLogs('myQuant.live.stop_replacement', 'WARNING') as logs:
            self.tick(bid=18100)
            self.tick(bid=18000)
        self.assertIn('Replacement attempt settled with exposure remaining', '\n'.join(logs.output))
        self.assertEqual(self.journal.state['orders'][REPLACEMENT]['phase'], 'TERMINAL')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.sdk.call_count, 3)
        self.assertNotIn('BUY:entry:flatten', self.journal.state['orders'])
