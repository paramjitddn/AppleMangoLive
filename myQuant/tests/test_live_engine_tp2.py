"""Drive the entire offline BUY, TP1 and TP2 sequence with broker evidence."""
from datetime import datetime, timedelta
from decimal import Decimal
import unittest
from unittest.mock import call

from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.tp2_handoff import TargetHandoffState as State
from myQuant.live.trader import OperatorEngineEvent
from myQuant.tests.test_live_engine_tp1 import HANDOFF, LiveEngineTp1Fixture


RATCHET = f'{HANDOFF}/restore'
TP2 = f'{RATCHET}:tp2'


class LiveEngineTp2Fixture(LiveEngineTp1Fixture):
    tp2_working_seconds = 6

    @property
    def tp2(self):
        return self.trader._live_entry_protection.tp2_progress

    @property
    def tp2_handoff(self):
        return self.journal.state['orders'][RATCHET]['tp2_handoff']

    def arm_ratchet(self):
        # Allow a two-lot TP2 remainder while keeping both risk caps at 5%.
        self.trader.position_manager.first_trade_lots = 3
        self.arm_initial(quantity=195, additional_ids={
            f'{TP2}/target': 'tp2-target',
            f'{TP2}/restore': 'tp2-restored',
        })
        self.cancel_initial()
        self.tp1_order = self.confirm_cancel_and_send_target(net=195)
        self.tp1_order.update(status='complete', filledshares='65')
        self.tp1_fill = self.fill('tp1-target', 'tp1-fill', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.tick(bid=20500)
        self.snapshot(self.tp1_order, fills=(self.tp1_fill,))
        self.assertIs(self.tp1, State.RESTORE_PENDING)
        self.ratchet = self.restored_row(quantity=130, trigger='200.00', limit='199.00')
        self.publish_tp2()
        self.assertIs(self.tp1, State.RESTORED)
        self.assertIs(self.tp2, State.IDLE)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

    def publish_tp2(self, *extra, net=130, fills=()):
        self.snapshot(self.tp1_order, self.ratchet, *extra, net=net, fills=(self.tp1_fill, *fills))

    def cancel_ratchet(self):
        self.tick(bid=20500)
        self.assertIs(self.tp2, State.STOP_SETTLEMENT)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.cancel.call_args_list, [call('stop-parent', 'STOPLOSS'), call('restored-stop', 'STOPLOSS')])
        self.assertEqual(self.sdk.call_count, 4)
        self.assertNotIn('stop_cancelled_at', self.tp2_handoff)

    def confirm_cancel_and_send_tp2(self):
        self.ratchet['status'] = 'cancelled'
        self.publish_tp2()
        self.assertIs(self.tp2, State.TARGET_WORKING)
        self.assertEqual(self.tp2_handoff['stop_cancelled_at'], self.at.isoformat())
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], Decimal(order['price']), order['ordertype'], order['variety']),
                         ('130', Decimal('205'), 'LIMIT', 'NORMAL'))
        return self.sell_row(order['ordertag'], 'tp2-target', self.at) | {'price': '205.00'}


class LiveEngineTp2Tests(LiveEngineTp2Fixture, unittest.TestCase):
    def test_new_bid_after_ratchet_confirmation_and_settled_full_fill_close_the_trade(self):
        self.arm_ratchet()
        self.tick(bid=20495)
        self.assertIs(self.tp2, State.IDLE)
        self.cancel_ratchet()
        target = self.confirm_cancel_and_send_tp2()
        target.update(status='complete', filledshares='130')
        fill = self.fill('tp2-target', 'tp2-fill', 'SELL', 130, self.at) | {'fillprice': '205.00'}
        self.publish_tp2(target, net=0)
        self.assertIs(self.tp2, State.UNVERIFIED)
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.assertEqual(self.trader.active_position_id, 'entry-order')
        self.assertNotIn('protection_end', self.tp2_handoff)
        with self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs:
            self.publish_tp2(target, net=0, fills=(fill,))
            self.assertIs(self.tp2, State.FLAT)
            self.assertIs(self.protection.state, BslState.FLAT)
            self.assertIsNone(self.trader.active_position_id)
            self.assertFalse(self.trader.strategy.in_position)
            self.assertEqual(self.tp2_handoff['protection_end'], {'at': self.at.isoformat(), 'state': 'FLAT'})
            completed_at = self.journal.state['orders']['BUY:entry']['completed_at']
            self.assertEqual(datetime.fromisoformat(completed_at), self.at)
            self.publish_tp2(target, net=0, fills=(fill,))
            self.assertEqual(self.journal.state['orders']['BUY:entry']['completed_at'], completed_at)
        intervals = [line for line in logs.output if '[TP2 HANDOFF] event=protection_interval' in line]
        self.assertEqual(len(intervals), 1)
        self.assertIn('unprotected_ms=2000.000', intervals[0])
        self.assertEqual(self.sdk.call_count, 5)

    def test_late_partial_fill_restores_only_the_remainder_and_requires_a_new_crossing(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        target = self.confirm_cancel_and_send_tp2()
        deadline = self.tp2_handoff['deadline']
        self.assertEqual(datetime.fromisoformat(deadline), self.at + timedelta(seconds=self.tp2_working_seconds))
        self.publish_tp2(target)
        self.tick(bid=20495)
        self.assertIs(self.tp2, State.TARGET_WORKING)
        self.assertEqual(self.tp2_handoff['deadline'], deadline)
        self.assertEqual(self.cancel.call_args, call('restored-stop', 'STOPLOSS'))
        self.at = datetime.fromisoformat(deadline)
        self.trader._process_clock_event(self.at)
        self.assertEqual(self.cancel.call_args, call('tp2-target', 'NORMAL'))
        self.assertIs(self.tp2, State.TARGET_SETTLEMENT)
        target.update(status='cancelled', filledshares='65')
        fill = self.fill('tp2-target', 'tp2-fill', 'SELL', 65, self.at) | {'fillprice': '205.00'}
        self.publish_tp2(target, net=65)
        self.assertEqual(self.sdk.call_count, 5)
        self.tick(bid=20495)
        self.publish_tp2(target, net=65, fills=(fill,))
        self.assertIs(self.tp2, State.RESTORE_PENDING)
        restored = self.restored_row(quantity=65, trigger='200.00', limit='199.00', order_id='tp2-restored')
        self.publish_tp2(target, restored, net=65, fills=(fill,))
        self.assertIs(self.tp2, State.RESTORED)
        self.assertEqual(self.tp2_handoff['protection_end']['state'], 'RESTORED')
        self.tick(bid=20500)
        self.tick(bid=20505)
        self.assertEqual(self.cancel.call_count, 3)
        self.tick(bid=20495)
        self.tick(bid=20500)
        self.assertEqual(self.cancel.call_args, call('tp2-restored', 'STOPLOSS'))
        self.assertIn('tp2_handoff', self.journal.state['orders'][f'{TP2}/restore'])
        self.assertEqual(self.sdk.call_count, 6)

    def test_ratchet_child_has_priority_over_tp2_during_cancellation(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        self.ratchet['status'] = 'complete'
        child = self.sell_row(None, 'ratchet-child', self.at, filled=65) | {
            'parentorderid': 'restored-stop', 'price': '199.00',
        }
        fill = self.fill('ratchet-child', 'ratchet-fill', 'SELL', 65, self.at) | {'fillprice': '199.00'}
        self.publish_tp2(child, net=65, fills=(fill,))
        self.assertIs(self.tp2, State.PROTECTIVE_EXIT)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertNotIn('stop_cancelled_at', self.tp2_handoff)
        self.assertEqual(self.sdk.call_count, 4)

    def test_stale_target_bid_during_stop_settlement_cannot_send_tp2(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        self.at += timedelta(seconds=3)
        self.ratchet['status'] = 'cancelled'
        self.publish_tp2()
        self.assertIs(self.tp2, State.UNPROTECTED)
        self.assertEqual(self.sdk.call_count, 4)
        self.tick(bid=20300)
        self.assertIs(self.tp2, State.RESTORE_PENDING)
        self.restored_row(quantity=130, trigger='200.00', limit='199.00', order_id='tp2-restored')

    def test_lost_target_acknowledgement_and_deadline_survive_reopen(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        self.sdk.side_effect = TimeoutError
        target = self.confirm_cancel_and_send_tp2()
        saved = self.tp2_handoff
        self.journal.close()
        self.journal = self.open_journal()
        self.tp2_working_seconds = 60
        self.reattach()
        self.at = datetime.fromisoformat(saved['deadline'])
        self.trader._process_clock_event(self.at)
        self.assertEqual(self.cancel.call_count, 2)
        self.publish_tp2(target)
        self.assertEqual(self.tp2_handoff['deadline'], saved['deadline'])
        self.assertEqual(self.tp2_handoff['stop_cancelled_at'], saved['stop_cancelled_at'])
        self.assertEqual(self.cancel.call_args, call('tp2-target', 'NORMAL'))
        self.assertIs(self.tp2, State.TARGET_SETTLEMENT)
        self.assertEqual(self.sdk.call_count, 5)

    def test_shutdown_clock_cancels_owned_target_and_preserves_flatten_intent(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        target = self.confirm_cancel_and_send_tp2()
        self.publish_tp2(target)
        self.trader._engine_events.put(OperatorEngineEvent(command='STOP', reason='Operator Stop'))
        self.drain()
        self.trader._process_clock_event(self.at)
        self.assertIs(self.tp2, State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel.call_args, call('tp2-target', 'NORMAL'))
        self.assertEqual(self.tp2_handoff['decision'], 'PROTECT')
        target['status'] = 'cancelled'
        self.publish_tp2(target)
        self.tick(bid=20500)
        self.assertIs(self.tp2, State.PROTECTIVE_EXIT)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Operator Stop')
        self.assertEqual(self.sdk.call_count, 5)
        self.assertEqual(self.cancel.call_count, 3)

    def test_shutdown_before_tp2_leaves_the_confirmed_ratchet_working(self):
        self.arm_ratchet()
        self.trader._engine_events.put(OperatorEngineEvent(command='STOP', reason='Operator Stop'))
        self.drain()
        self.tick(bid=20500)
        self.publish_tp2()
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertEqual(self.sdk.call_count, 4)
        self.assertNotIn('tp2_handoff', self.journal.state['orders'][RATCHET])
