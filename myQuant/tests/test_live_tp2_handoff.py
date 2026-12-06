"""Offline TP2 handoff tests with exact journaled stops and broker fills."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from myQuant.live.angel_buy_cancellation import AngelOrderCancellation
from myQuant.live.bsl_protection import BSL_EXIT
from myQuant.live.execution_contract import Side
from myQuant.live.execution_journal import BrokerWriteThrottled, JournalError
from myQuant.live.tp2_handoff import Tp2State, advance_tp2
from myQuant.tests.test_execution_contract import request
from myQuant.tests.test_live_bsl_protection import LiveBslFixture


class LiveTp2HandoffTests(LiveBslFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.place_entry(filled=260, quantity=260)
        sent = self.at
        self.accept('tp1')
        self.journal.submit_live_exit(
            self.adapter, request(account_id='CLIENT', side=Side.SELL, intent_id='tp1', created_at=sent,
                                  quantity=130, reason='Take Profit 1'),
            at=sent, account_view=self.trader.broker_account_view, request_refresh=self.queue_refresh,
        )
        self.tp1 = self.sell_row(None, 'tp1', sent, status='complete', filled=130)
        self.trades = (*self.entry_trades, self.fill('tp1', 'tp1-fill', 'SELL', 130, sent))
        self.publish(net=130, orders=(self.entry_order, self.tp1), trades=self.trades)
        self.accept('stop-parent')
        self.step('203', tp1_quantity=130, stop_limit_price='199')
        self.stop_at = self.at
        self.stop = self.stop_row(quantity=130, trigger='200', limit='199')
        self.publish(net=130, orders=(self.entry_order, self.tp1, self.stop), trades=self.trades)
        self.sdk.reset_mock()
        self.cancel_sdk = Mock(side_effect=lambda order_id, variety: {
            'status': True, 'data': {'orderid': order_id},
        })
        self.cancellation = AngelOrderCancellation(
            SimpleNamespace(cancelOrder=self.cancel_sdk), account_id='CLIENT')

    def handoff(self, **changes):
        options = dict(contract=self.contract, at=self.at, stop_intent_id='bsl-1', handoff_id='tp2',
                       observed_price='205', target_eligible=True, target_limit_price='205',
                       exit_limit_price='198', working_seconds=3)
        options.update(changes)
        return advance_tp2(self.trader, self.adapter, self.cancellation, **options)

    def publish_tp2(self, *extra, net=130, trades=None, stop=None):
        self.publish(net=net, orders=(self.entry_order, self.tp1, stop or self.stop, *extra),
                     trades=self.trades if trades is None else trades)

    def saved(self):
        return self.journal.state['orders']['bsl-1']['tp2_handoff']

    def cancel_stop_and_submit_target(self):
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        self.accept('target-order')
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        live = self.journal.state['orders']['tp2/target']['request']
        return self.sell_row(live['tag'], 'target-order', self.at)

    def test_cancels_one_stop_and_sells_full_remainder_only_after_settlement(self):
        self.assertIs(self.handoff(target_eligible=False), Tp2State.IDLE)
        self.cancel_sdk.assert_not_called()
        captured = []

        def cancel(order_id, variety):
            data = json.loads(self.journal.path.read_text())
            captured.append((data['orders']['bsl-1']['tp2_handoff'], data['cancellations'][order_id]))
            return {'status': True, 'data': {'orderid': order_id}}

        self.cancel_sdk.side_effect = cancel
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.assertEqual(captured[0][0]['id'], 'tp2')
        self.assertEqual(captured[0][1]['outcome'], 'UNKNOWN')
        self.cancel_sdk.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.sdk.assert_not_called()
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        self.accept('target-order')
        sent = self.at
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['variety'], payload['transactiontype'], payload['quantity']),
                         ('NORMAL', 'SELL', '130'))
        row = self.sell_row(payload['ordertag'], 'target-order', sent, status='complete', filled=130)
        self.publish_tp2(row, net=0)
        self.assertIs(self.handoff(), Tp2State.UNVERIFIED)
        trades = (*self.trades, self.fill('target-order', 'tp2-fill', 'SELL', 130, sent))
        self.publish_tp2(row, net=0, trades=trades)
        self.assertIs(self.handoff(), Tp2State.FLAT)
        self.sdk.assert_called_once()

    def test_restart_after_unknown_cancel_keeps_original_reservation(self):
        self.cancel_sdk.side_effect = TimeoutError
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.publish_tp2()
        self.assertIs(self.handoff(working_seconds=10), Tp2State.STOP_SETTLEMENT)
        self.assertEqual(self.saved()['working_seconds'], 3)
        self.cancel_sdk.assert_called_once()
        self.sdk.assert_not_called()
        self.assertFalse(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        self.accept('target-order')
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        self.sdk.assert_called_once()

    def test_triggered_stop_child_wins_cancellation_race(self):
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='complete')
        child = dict(self.sell_row(None, 'stop-child', self.stop_at), parentorderid='stop-parent', price='199')
        self.publish_tp2(child)
        self.assertIs(self.handoff(), Tp2State.PROTECTIVE_EXIT)
        self.assertEqual(self.saved()['decision'], 'PROTECT')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.sdk.assert_not_called()
        self.publish_tp2(dict(child, status='complete', filledshares='130'), net=0)
        self.assertIs(self.handoff(), Tp2State.UNVERIFIED)
        trades = (*self.trades, self.fill('stop-child', 'stop-fill', 'SELL', 130, self.at))
        self.publish_tp2(dict(child, status='complete', filledshares='130'), net=0, trades=trades)
        self.assertIs(self.handoff(), Tp2State.FLAT)
        self.assertTrue(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.cancel_sdk.assert_called_once()
        self.sdk.assert_not_called()

    def test_target_loses_eligibility_before_submission_and_restores_the_ratchet(self):
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        self.assertIs(self.handoff(observed_price=None, target_eligible=None), Tp2State.UNPROTECTED)
        self.sdk.assert_not_called()
        self.accept('new-stop')
        self.assertIs(self.handoff(observed_price='203', target_eligible=False), Tp2State.RESTORE_PENDING)
        self.assertIsNone(self.saved()['deadline'])
        self.assertNotIn('tp2/target', self.journal.state['orders'])
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['ordertype'], payload['quantity'], Decimal(payload['triggerprice'])),
                         ('STOPLOSS_LIMIT', '130', Decimal('200')))
        row = self.sell_row(payload['ordertag'], 'new-stop', self.at, status='trigger pending')
        self.publish_tp2(dict(row, ordertype='STOPLOSS_LIMIT', variety='STOPLOSS',
                              price='199', triggerprice='200'))
        self.assertIs(self.handoff(), Tp2State.RESTORED)
        self.sdk.assert_called_once()

    def test_throttled_target_write_does_not_start_the_working_window(self):
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        with patch.object(self.journal, '_check_broker_write_budget', side_effect=BrokerWriteThrottled('throttled')):
            with self.assertRaises(BrokerWriteThrottled):
                self.handoff()
        self.assertIsNone(self.saved()['deadline'])
        self.assertNotIn('tp2/target', self.journal.state['orders'])
        self.sdk.assert_not_called()

        self.at += timedelta(seconds=4)
        self.publish_tp2()
        self.accept('target-order')
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        self.assertEqual(datetime.fromisoformat(self.saved()['deadline']), self.at + timedelta(seconds=3))
        self.sdk.assert_called_once()

    def test_target_working_window_survives_restart_and_partial_fill_restores_only_remainder(self):
        target = self.cancel_stop_and_submit_target()
        sent = self.at
        deadline = self.saved()['deadline']
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.saved()['deadline'], deadline)
        partial = dict(target, filledshares='65')
        fills = (*self.trades, self.fill('target-order', 'tp2-partial', 'SELL', 65, sent))
        self.publish_tp2(partial, net=65, trades=fills)
        self.assertIs(self.handoff(working_seconds=100, observed_price='204.95', target_eligible=False),
                      Tp2State.TARGET_WORKING)
        self.at = datetime.fromisoformat(deadline)
        self.assertIs(self.handoff(working_seconds=100), Tp2State.TARGET_SETTLEMENT)
        self.assertIs(self.handoff(), Tp2State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel_sdk.call_args_list, [call('stop-parent', 'STOPLOSS'), call('target-order', 'NORMAL')])
        self.sdk.assert_called_once()
        self.publish_tp2(dict(partial, status='cancelled'), net=65, trades=fills)
        self.accept('new-stop')
        self.assertIs(self.handoff(), Tp2State.RESTORE_PENDING)
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '65')
        self.assertEqual(Decimal(self.sdk.call_args.args[0]['triggerprice']), Decimal('200'))
        self.assertEqual(self.sdk.call_count, 2)

    def test_stop_breach_cancels_target_early_and_keeps_exit_due_on_rebound(self):
        target = self.cancel_stop_and_submit_target()
        sent = self.at
        self.publish_tp2(target)
        self.assertIs(self.handoff(observed_price='199'), Tp2State.TARGET_SETTLEMENT)
        self.assertLess(self.at, datetime.fromisoformat(self.saved()['deadline']))
        self.assertEqual(self.saved()['decision'], 'PROTECT')
        self.assertEqual(self.cancel_sdk.call_args, call('target-order', 'NORMAL'))
        self.sdk.assert_called_once()
        fills = (*self.trades, self.fill('target-order', 'tp2-partial', 'SELL', 65, sent))
        self.publish_tp2(dict(target, status='cancelled', filledshares='65'), net=65, trades=fills)
        self.accept('protective-exit')
        self.assertIs(self.handoff(observed_price='201'), Tp2State.PROTECTIVE_EXIT)
        self.assertEqual(self.sdk.call_args.args[0]['ordertype'], 'LIMIT')
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '65')
        self.assertEqual(self.journal.state['orders']['tp2/protect']['request']['reason'], BSL_EXIT)

    def test_invalid_target_or_journal_write_failure_preserves_the_working_stop(self):
        self.assertIs(self.handoff(target_limit_price='205.01'), Tp2State.IDLE)
        self.assertIs(self.handoff(observed_price=None), Tp2State.IDLE)
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')), \
             self.assertRaisesRegex(JournalError, 'Journal write failed'):
            self.handoff()
        self.cancel_sdk.assert_not_called()
        self.sdk.assert_not_called()

    def test_expired_target_without_ack_cannot_be_cancelled_until_identity_is_recovered(self):
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp2()
        self.sdk.side_effect = TimeoutError
        sent = self.at
        self.assertIs(self.handoff(), Tp2State.TARGET_WORKING)
        tag = self.sdk.call_args.args[0]['ordertag']
        self.at += timedelta(seconds=3)
        self.assertIs(self.handoff(), Tp2State.TARGET_SETTLEMENT)
        self.cancel_sdk.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.sdk.assert_called_once()
        self.publish_tp2(self.sell_row(tag, 'target-order', sent))
        self.assertIs(self.handoff(), Tp2State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel_sdk.call_args, call('target-order', 'NORMAL'))
        self.sdk.assert_called_once()

    def test_restart_before_cancel_rechecks_target_before_giving_up_protection(self):
        self.journal.begin_tp2_handoff('bsl-1', 'tp2', self.at, 3)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIs(self.handoff(target_eligible=False), Tp2State.STOP_SETTLEMENT)
        self.assertIs(self.handoff(target_eligible=None), Tp2State.STOP_SETTLEMENT)
        self.cancel_sdk.assert_not_called()
        self.sdk.assert_not_called()
        self.assertIs(self.handoff(), Tp2State.STOP_SETTLEMENT)
        self.cancel_sdk.assert_called_once_with('stop-parent', 'STOPLOSS')

    def test_logs_trace_decisions_and_broker_settlement_without_repeated_status(self):
        with self.assertLogs('myQuant.live', level='INFO') as captured:
            target = self.cancel_stop_and_submit_target()
            sent = self.at
            self.handoff()
            self.handoff()
            fills = (*self.trades, self.fill('target-order', 'tp2-fill', 'SELL', 130, sent))
            complete = dict(target, status='complete', filledshares='130')
            self.publish_tp2(complete, net=0, trades=fills)
            self.publish_tp2(complete, net=0, trades=fills)
            self.assertIs(self.handoff(), Tp2State.FLAT)
            self.assertIs(self.handoff(), Tp2State.FLAT)
        logs = '\n'.join(captured.output)
        for event in ('authorized', 'cancel_dispatch', 'cancel_result', 'window_started',
                      'placement_request', 'placement_result', 'broker_settled'):
            self.assertIn(f'[TP2 HANDOFF] event={event}', logs)
        self.assertIn('variety=STOPLOSS', logs)
        self.assertIn('intent=tp2/target deadline=', logs)
        self.assertIn('intent=tp2/target order=target-order status=COMPLETE filled=130', logs)
        statuses = [line for line in captured.output if '[TP2 HANDOFF] event=status' in line]
        for state in ('TARGET_WORKING', 'FLAT'):
            self.assertEqual(sum(f'state={state} ' in line for line in statuses), 1)
