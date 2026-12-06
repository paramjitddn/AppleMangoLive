"""Offline cancel-confirm-replace of an exact released protective LIMIT."""
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.live.angel_buy_cancellation import AngelOrderCancellation
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.bsl_protection import BSL_EXIT
from myQuant.live.stop_replacement import ReplaceStatus, advance_protective_replacement
from myQuant.tests.test_live_stop_repricing import LiveStopRepricingFixture


class LiveStopReplacementTests(LiveStopRepricingFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.place_entry()
        self.release()
        self.sdk.reset_mock()
        self.cancel_sdk = Mock(return_value={'status': True, 'data': {'orderid': 'stop-child'}})
        self.cancellation = AngelOrderCancellation(SimpleNamespace(cancelOrder=self.cancel_sdk), account_id='CLIENT')

    def rejected_amendment(self):
        self.modify_sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        self.assertIs(self.reprice(self.quote()).result.outcome, PlacementOutcome.REJECTED)
        self.publish_released()
        self.assertEqual(self.pending()['phase'], 'REJECTED')

    def fallback(self, quote=None, *, refused=False, intent_id='bsl-replacement'):
        return advance_protective_replacement(
            self.trader, self.adapter, self.cancellation, intent_id='bsl-1', replacement_intent_id=intent_id,
            contract=self.contract, at=self.at, quote=quote, max_quote_age_seconds=2, modification_unavailable=refused,
        )

    def saved_plan(self):
        return self.journal.state['orders']['bsl-1']['replacement']

    def test_partial_fill_during_cancel_reprices_only_the_confirmed_remainder(self):
        self.rejected_amendment()
        recorded = []
        response = self.cancel_sdk.return_value

        def cancel(order_id, variety):
            data = json.loads(self.journal.path.read_text())
            recorded.append((data['orders']['bsl-1']['replacement'], data['cancellations'][order_id]))
            return response

        self.cancel_sdk.side_effect = cancel
        sent = self.at
        with self.assertLogs('myQuant.live', level='INFO') as events:
            self.assertIs(self.fallback(self.quote(), refused=True).status, ReplaceStatus.WAIT_CANCEL)
            self.assertEqual(recorded[0][0]['intent_id'], 'bsl-replacement')
            self.assertEqual(recorded[0][1]['outcome'], 'UNKNOWN')
            self.cancel_sdk.assert_called_once_with('stop-child', 'NORMAL')
            sell = self.fill('stop-child', 'late-stop-fill', 'SELL', 65, sent) | {'fillprice': '187'}
            fills = (*self.entry_trades, sell)
            self.publish_released(net=65, trades=fills, filledshares='65')
            waiting = self.fallback()
            self.assertIs(waiting.status, ReplaceStatus.WAIT_CANCEL)
            self.assertEqual(waiting.quantity, 65)
            self.publish_released(net=65, status='cancelled', filledshares='65')
            self.assertIs(self.fallback(self.quote('182')).status, ReplaceStatus.BLOCKED)
            self.assertIsNone(self.saved_plan()['settled_at'])
            old_quote = self.quote('183')
            self.publish_released(net=65, trades=fills, status='cancelled', filledshares='65')
            self.assertIn('predates broker settlement', self.fallback(old_quote).reason)
            self.sdk.assert_not_called()

            self.accept('new-exit')
            placed = self.at
            result = self.fallback(self.quote('182'))
            self.assertIs(result.status, ReplaceStatus.WAIT_REPLACEMENT)
            self.assertEqual(result.quantity, 65)
            payload = self.sdk.call_args.args[0]
            self.assertEqual((payload['quantity'], payload['price'], payload['ordertype']), ('65', '182', 'LIMIT'))
            self.assertIs(self.fallback(self.quote('181')).status, ReplaceStatus.WAIT_REPLACEMENT)
            self.sdk.assert_called_once()

            final = self.fill('new-exit', 'replacement-fill', 'SELL', 65, placed) | {'fillprice': '182'}
            old = dict(self.released, status='cancelled', filledshares='65')
            row = self.sell_row(payload['ordertag'], 'new-exit', placed, status='complete', quantity=65, filled=65)
            for _ in range(2):
                self.publish(net=0, orders=(self.entry_order, self.stop_parent, old, row), trades=(*fills, final))
            self.assertIs(self.fallback().status, ReplaceStatus.FLAT)
            self.assertFalse(self.trader.is_running)
        log = '\n'.join(events.output)
        self.assertIn('old_order=stop-child new_order=new-exit replacement_intent=bsl-replacement', log)
        self.assertIn('event=old_order_settled replacement_intent=bsl-replacement old_order=stop-child '
                      'status=CANCELLED filled=65', log)
        self.assertEqual(log.count('leg=old order=stop-child fill=late-stop-fill'), 1)
        self.assertEqual(log.count('leg=new order=new-exit fill=replacement-fill'), 1)

    def test_cancel_and_placement_timeouts_survive_reopen_without_duplicate_requests(self):
        self.rejected_amendment()
        self.cancel_sdk.side_effect = TimeoutError
        self.assertIs(self.fallback(self.quote(), refused=True).status, ReplaceStatus.WAIT_CANCEL)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.publish_released()
        self.assertIs(self.fallback(self.quote('182')).status, ReplaceStatus.WAIT_CANCEL)
        self.cancel_sdk.assert_called_once()
        self.sdk.assert_not_called()
        self.assertEqual(self.journal.state['cancellations']['stop-child']['outcome'], 'UNKNOWN')
        self.publish_released(status='cancelled')
        self.sdk.side_effect = TimeoutError
        sent = self.at
        attempt = self.fallback(self.quote('182'))
        self.assertIs(attempt.result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertIs(self.fallback(self.quote('181')).status, ReplaceStatus.WAIT_REPLACEMENT)
        self.assertIs(self.fallback(self.quote('181'), intent_id='duplicate').status, ReplaceStatus.BLOCKED)
        payload = self.sdk.call_args.args[0]
        row = self.sell_row(payload['ordertag'], 'exact-replacement', sent)
        self.publish(net=130, orders=(self.entry_order, self.stop_parent, dict(self.released, status='cancelled'), row),
                     trades=self.entry_trades)
        self.assertEqual(self.journal.state['orders']['bsl-replacement']['order_id'], 'exact-replacement')
        self.assertIs(self.fallback().status, ReplaceStatus.WAIT_REPLACEMENT)
        self.sdk.assert_called_once()

    def test_full_fill_during_cancellation_finishes_without_a_replacement(self):
        self.rejected_amendment()
        sent = self.at
        self.assertIs(self.fallback(self.quote(), refused=True).status, ReplaceStatus.WAIT_CANCEL)
        self.publish_released(net=0, status='complete', filledshares='130')
        self.assertIs(self.fallback().status, ReplaceStatus.BLOCKED)
        fills = (*self.entry_trades, self.fill('stop-child', 'complete-fill', 'SELL', 130, sent))
        self.publish_released(net=0, trades=fills, status='complete', filledshares='130')
        self.assertIs(self.fallback().status, ReplaceStatus.FLAT)
        self.assertIsNotNone(self.saved_plan()['settled_at'])
        self.assertFalse(self.trader.is_running)
        self.sdk.assert_not_called()

    def test_unresolved_modify_has_no_fallback_even_if_requested(self):
        self.modify_sdk.side_effect = TimeoutError
        self.reprice(self.quote())
        self.publish_released()
        self.assertIs(self.fallback(self.quote(), refused=True).status, ReplaceStatus.BLOCKED)
        self.assertNotIn('replacement', self.journal.state['orders']['bsl-1'])
        self.cancel_sdk.assert_not_called()
        self.sdk.assert_not_called()

    def test_requires_order_specific_refusal_and_valid_bid_before_recording_cancel(self):
        self.rejected_amendment()
        self.assertIs(self.fallback(self.quote()).status, ReplaceStatus.IDLE)
        self.assertIs(self.fallback(self.quote(floor='186'), refused=True).status, ReplaceStatus.BLOCKED)
        stale = replace(self.quote(), as_of=self.at - timedelta(seconds=3))
        self.assertIs(self.fallback(stale, refused=True).status, ReplaceStatus.BLOCKED)
        self.assertNotIn('replacement', self.journal.state['orders']['bsl-1'])
        self.cancel_sdk.assert_not_called()
        self.sdk.assert_not_called()
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)

    def test_journal_write_failure_prevents_the_initial_cancel(self):
        self.rejected_amendment()
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
            self.assertIs(self.fallback(self.quote(), refused=True).status, ReplaceStatus.BLOCKED)
        self.cancel_sdk.assert_not_called()
        self.sdk.assert_not_called()
        self.journal.close()
        self.journal = self.open_journal()
        self.assertNotIn('replacement', self.journal.state['orders']['bsl-1'])
