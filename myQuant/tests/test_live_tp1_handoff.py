"""Offline TP1 partial allocation with serialized stop and target orders."""
from datetime import datetime
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from myQuant.core.position_manager import PositionManager
from myQuant.live.angel_buy_cancellation import AngelOrderCancellation
from myQuant.live.bsl_protection import BSL_EXIT, INITIAL_BSL, TP1_RATCHET
from myQuant.live.tp2_handoff import TargetHandoffState as State, advance_tp1, advance_tp2
from myQuant.tests.test_live_bsl_protection import LiveBslFixture


class LiveTp1HandoffTests(LiveBslFixture, unittest.TestCase):
    def prepare(self, quantity=260):
        self.place_entry(filled=quantity, quantity=quantity)
        self.accept('initial-stop')
        self.step('203')
        self.stop_at = self.at
        self.stop = self.stop_row(order_id='initial-stop', quantity=quantity)
        self.publish(net=quantity, orders=(self.entry_order, self.stop), trades=self.entry_trades)
        self.sdk.reset_mock()
        self.cancel_sdk = Mock(side_effect=lambda order_id, variety: {
            'status': True, 'data': {'orderid': order_id},
        })
        self.cancellation = AngelOrderCancellation(
            SimpleNamespace(cancelOrder=self.cancel_sdk), account_id='CLIENT')

    def handoff(self, **changes):
        options = dict(contract=self.contract, at=self.at, stop_intent_id='bsl-1', handoff_id='tp1-a',
                       observed_price='202', target_eligible=True, target_limit_price='202',
                       ratchet_limit_price='199', exit_limit_price='187', working_seconds=3, tp1_quantity=130)
        options.update(changes)
        return advance_tp1(self.trader, self.adapter, self.cancellation, **options)

    def publish_tp1(self, *extra, net=260, trades=None, stop=None):
        self.publish(net=net, orders=(self.entry_order, stop or self.stop, *extra),
                     trades=self.entry_trades if trades is None else trades)

    def send_target(self, quantity=130, net=260):
        self.assertIs(self.handoff(tp1_quantity=quantity), State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='cancelled')
        self.publish_tp1(net=net)
        self.accept('target-a')
        self.assertIs(self.handoff(tp1_quantity=quantity), State.TARGET_WORKING)
        tag = self.sdk.call_args.args[0]['ordertag']
        return self.sell_row(tag, 'target-a', self.at, quantity=quantity)

    def test_partial_fill_restore_then_sell_only_owed_and_apply_ratchet_after_restart(self):
        self.prepare()
        self.risk['bsl_arming_mode'] = 'DELAYED'
        self.assertIs(self.handoff(target_eligible=False), State.IDLE)
        self.cancel_sdk.assert_not_called()
        observed = []
        cancel_response = self.cancel_sdk.side_effect

        def cancel(order_id, variety):
            saved = json.loads(self.journal.path.read_text())
            observed.append(saved['orders']['entry-1']['tp1_quantity'])
            return cancel_response(order_id, variety)

        self.cancel_sdk.side_effect = cancel
        with self.assertLogs('myQuant.live', level='INFO') as events:
            target = self.send_target()
            self.assertEqual(observed, [130])
            self.assertEqual(self.sdk.call_args.args[0]['quantity'], '130')
            placed = self.at
            partial = dict(target, filledshares='65')
            fills = (*self.entry_trades, self.fill('target-a', 'tp1-fill-a', 'SELL', 65, placed))
            self.publish_tp1(partial, net=195, trades=fills)
            self.assertIs(self.handoff(target_eligible=False, observed_price='201.95'), State.TARGET_WORKING)
            self.assertIs(self.handoff(), State.TARGET_WORKING)
            self.journal.close()
            self.journal = self.open_journal()
            self.assertIsNone(self.journal.fault)
            manager = self.trader.position_manager
            self.trader.position_manager = PositionManager(manager.config, self.trader.capital, contract_lot_size=65)
            self.trader.position_manager._save_checkpoint = Mock()
            self.publish_tp1(partial, net=195, trades=fills)
            self.assertEqual(len(self.trader.position_manager.confirmed_executions), 2)
            handoff = self.journal.state['orders']['bsl-1']['tp1_handoff']
            self.at = datetime.fromisoformat(handoff['deadline'])
            self.assertIs(self.handoff(tp1_quantity=None), State.TARGET_SETTLEMENT)
            self.assertIs(self.handoff(tp1_quantity=None), State.TARGET_SETTLEMENT)
            self.assertEqual(self.cancel_sdk.call_args_list,
                             [call('initial-stop', 'STOPLOSS'), call('target-a', 'NORMAL')])
            self.sdk.assert_called_once()

            self.accept('restored-stop')
            cancelled = dict(partial, status='cancelled')
            self.publish_tp1(cancelled, net=195)
            self.assertIs(self.handoff(tp1_quantity=None), State.UNVERIFIED)
            self.sdk.assert_called_once()
            self.publish_tp1(cancelled, net=195, trades=fills)
            self.assertIs(self.handoff(tp1_quantity=None), State.RESTORE_PENDING)
            restored_payload = self.sdk.call_args.args[0]
            self.assertEqual((restored_payload['quantity'], Decimal(restored_payload['triggerprice'])),
                             ('195', Decimal('188')))
            restored = dict(self.sell_row(restored_payload['ordertag'], 'restored-stop', self.at,
                                         status='trigger pending', quantity=195),
                            ordertype='STOPLOSS_LIMIT', variety='STOPLOSS', triggerprice='188', price='187')
            self.publish_tp1(cancelled, restored, net=195, trades=fills)
            self.assertIs(self.handoff(tp1_quantity=None), State.RESTORED)

            retry = dict(stop_intent_id='tp1-a/restore', handoff_id='tp1-b', tp1_quantity=None)
            self.assertIs(self.handoff(**(retry | {'tp1_quantity': 195})), State.UNVERIFIED)
            self.assertEqual(self.cancel_sdk.call_count, 2)
            self.assertIs(self.handoff(**retry), State.STOP_SETTLEMENT)
            self.assertEqual(self.cancel_sdk.call_args, call('restored-stop', 'STOPLOSS'))
            restored = dict(restored, status='cancelled')
            self.publish_tp1(cancelled, restored, net=195, trades=fills)
            sent = self.at
            self.accept('target-b')
            self.assertIs(self.handoff(**retry), State.TARGET_WORKING)
            self.assertEqual(self.sdk.call_args.args[0]['quantity'], '65')
            target_b = self.sell_row(self.sdk.call_args.args[0]['ordertag'], 'target-b', sent,
                                     quantity=65, status='complete', filled=65)
            final_fills = (*fills, self.fill('target-b', 'tp1-fill-b', 'SELL', 65, sent))
            for _ in range(2):
                self.publish_tp1(cancelled, restored, target_b, net=130, trades=final_fills)
            self.accept('ratchet-stop')
            self.assertIs(self.handoff(**retry), State.RESTORE_PENDING)
            ratchet_payload = self.sdk.call_args.args[0]
            self.assertEqual((ratchet_payload['quantity'], Decimal(ratchet_payload['triggerprice'])),
                             ('130', Decimal('200')))
            orders = self.journal.state['orders']
            self.assertEqual(orders['tp1-a/restore']['request']['reason'], INITIAL_BSL)
            self.assertEqual(orders['tp1-b/restore']['request']['reason'], TP1_RATCHET)
            self.assertEqual([fill.fill_id for fill in self.trader.position_manager.confirmed_executions],
                             ['buy-fill', 'tp1-fill-a', 'tp1-fill-b'])
            ratchet = dict(self.sell_row(ratchet_payload['ordertag'], 'ratchet-stop', self.at, status='trigger pending'),
                           ordertype='STOPLOSS_LIMIT', variety='STOPLOSS', price='199', triggerprice='200')
            self.publish_tp1(cancelled, restored, target_b, ratchet, net=130, trades=final_fills)
            self.assertIs(self.handoff(**retry), State.RESTORED)
            self.assertIs(advance_tp2(
                self.trader, self.adapter, self.cancellation, contract=self.contract, at=self.at,
                stop_intent_id='tp1-b/restore', handoff_id='tp2-after-tp1', observed_price='205',
                target_eligible=True, working_seconds=3, target_limit_price='205',
            ), State.STOP_SETTLEMENT)
        log = '\n'.join(events.output)
        for value in ('planned=130 confirmed=65 owed=65', 'planned=130 confirmed=130 owed=0',
                      'reason=Base stop protection quantity=195', 'reason=TP1 ratchet protection quantity=130'):
            self.assertIn(value, log)
        self.assertEqual(log.count('handoff=tp1-a stop_intent=bsl-1 '
                                   'state=TARGET_WORKING quantity=195 planned=130 confirmed=65 owed=65'), 1)

    def test_stop_child_fill_takes_priority_and_does_not_advance_tp1(self):
        self.prepare()
        self.assertIs(self.handoff(), State.STOP_SETTLEMENT)
        self.stop = dict(self.stop, status='complete')
        child = dict(self.sell_row(None, 'stop-child', self.stop_at, quantity=260),
                     parentorderid='initial-stop', price='187', filledshares='65')
        fills = (*self.entry_trades, self.fill('stop-child', 'stop-fill', 'SELL', 65, self.at))
        self.publish_tp1(child, net=195, trades=fills)
        with self.assertLogs('myQuant.live.tp2_handoff', level='INFO') as events:
            self.assertIs(self.handoff(), State.PROTECTIVE_EXIT)
        self.assertIn('planned=130 confirmed=0 owed=130', '\n'.join(events.output))
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.sdk.assert_not_called()
        self.cancel_sdk.assert_called_once()

    def test_reversal_cancels_target_then_sells_broker_confirmed_remainder(self):
        self.prepare()
        target = self.send_target()
        sent = self.at
        self.publish_tp1(target)
        self.assertIs(self.handoff(observed_price='186'), State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel_sdk.call_args, call('target-a', 'NORMAL'))
        self.sdk.assert_called_once()
        fills = (*self.entry_trades, self.fill('target-a', 'late-target-fill', 'SELL', 65, sent))
        self.publish_tp1(dict(target, status='cancelled', filledshares='65'), net=195, trades=fills)
        self.accept('protective-exit')
        self.assertIs(self.handoff(observed_price='190'), State.PROTECTIVE_EXIT)
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '195')
        self.assertEqual(self.journal.state['orders']['tp1-a/protect']['request']['reason'], BSL_EXIT)

    def test_tp1_can_close_one_lot_without_placing_an_extra_stop(self):
        self.prepare(65)
        target = self.send_target(quantity=65, net=65)
        fills = (*self.entry_trades, self.fill('target-a', 'one-lot-target', 'SELL', 65, self.at))
        self.publish_tp1(dict(target, status='complete', filledshares='65'), net=0, trades=fills)
        self.assertIs(self.handoff(tp1_quantity=65), State.FLAT)
        self.sdk.assert_called_once()

    def test_completed_tp1_with_ratchet_already_breached_starts_protective_exit(self):
        self.prepare()
        target = self.send_target()
        fills = (*self.entry_trades, self.fill('target-a', 'tp1-complete', 'SELL', 130, self.at))
        self.publish_tp1(dict(target, status='complete', filledshares='130'), net=130, trades=fills)
        self.accept('protective-exit')
        self.assertIs(self.handoff(observed_price='199', exit_limit_price='198.95'), State.PROTECTIVE_EXIT)
        self.assertEqual(self.sdk.call_args.args[0]['ordertype'], 'LIMIT')
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '130')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
