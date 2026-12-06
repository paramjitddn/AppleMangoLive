"""Broker-confirmed history across partial exits, completion and restart."""
from datetime import time
from decimal import Decimal
import unittest
from unittest.mock import Mock, patch

from myQuant.core.events import TradingSignal
from myQuant.core.position_manager import PositionManager
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.trader import get_strategy
from myQuant.tests.test_live_engine_tp2 import LiveEngineTp2Fixture, TP2
from myQuant.tests.test_live_placement_journal import recovery_row
from myQuant.utils.config_helper import validate_and_freeze_config


class LiveExitHistoryTests(LiveEngineTp2Fixture, unittest.TestCase):
    automatic_flatten = True
    strategy_close = True

    def open_journal(self):
        journal = IntentJournal(self.path, account_id='CLIENT', run_profile='STREAM_LIVE',
                                authorization_id='test', allow_second_entry=True)
        self.addCleanup(journal.close)
        self.trader.intent_journal = journal
        return journal

    @property
    def history(self):
        return list(self.trader.strategy.exit_pattern_history)

    def arm_ratchet(self):
        self.trader._stop_after_flatten = False
        self.trader.position_manager.first_trade_lots = 4
        self.trader.strategy.tp2_adverse_ratchet_enabled = True
        self.arm_initial(quantity=260, additional_ids={f'{TP2}/target': 'tp2-target'})
        self.cancel_initial()
        self.tp1_order = self.confirm_cancel_and_send_target(net=260, target_quantity=130)
        first = self.fill('tp1-target', 'tp1-1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.tp1_order['filledshares'] = '65'
        for _ in range(2):
            self.snapshot(self.tp1_order, net=195, fills=(first,))
            self.assertEqual(self.history, [])

        tp1_at = self.at
        second = self.fill('tp1-target', 'tp1-2', 'SELL', 65, tp1_at) | {'fillprice': '202.50'}
        self.tp1_fills = (first, second)
        self.tp1_order.update(status='complete', filledshares='130')
        self.snapshot(self.tp1_order, fills=(first,))
        self.assertEqual(self.history, [])
        self.tick(bid=20200)
        self.snapshot(self.tp1_order, fills=self.tp1_fills)
        self.ratchet = self.restored_row(quantity=130, trigger='200.00', limit='199.00')
        self.publish_tp2()
        self.publish_tp2()

        tp1, = self.history
        self.assertEqual((tp1.normalized_outcome, tp1.is_final_exit, tp1.quantity, tp1.remaining_quantity),
                         ('TP1', False, 130, 130))
        self.assertEqual((tp1.exit_price, tp1.gross_pnl, tp1.pnl, tp1.broker_order_ids),
                         (202.25, 292.50, None, ('tp1-target',)))
        self.assertEqual(tp1.exit_time, tp1_at)
        self.assertFalse(self.trader.strategy._last_completed_setup_hit_tp2())

    def publish_tp2(self, *extra, net=130, fills=()):
        self.snapshot(self.tp1_order, self.ratchet, *extra, net=net, fills=(*self.tp1_fills, *fills))

    def rebuild_and_open_second(self, final_order, final_fill, *, prior_tp2, total_gross):
        original = self.history
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        trader = self.trader
        manager = PositionManager(trader.position_manager.config, trader.capital, contract_lot_size=65)
        manager._save_checkpoint = Mock()
        trader.position_manager = manager
        trader.strategy = get_strategy(validate_and_freeze_config(trader.config))
        trader.strategy.position_manager = manager
        trader.strategy.tp2_adverse_ratchet_enabled = True
        trader.strategy.observe_classified_tick = Mock()
        trader.strategy.get_entry_readiness = Mock(return_value=(True, ()))
        trader.strategy.get_effective_session_times = Mock(return_value=(time(9, 15), time(15, 25)))
        trader.strategy.evaluate_tick = self.evaluate
        trader.active_position_id = None
        self.reattach()
        trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        with patch.object(self.service, '_last_capital_read', float('-inf')):
            self.service._read_capital_once()
        self.drain()
        first_orders = (self.entry, self.stop, self.tp1_order, self.ratchet, final_order)
        first_fills = (*self.buy_fills, *self.tp1_fills, final_fill)
        self.publish(net=0, orders=first_orders, trades=first_fills[:-1])
        self.assertEqual(self.history, [])
        writes = self.sdk.call_count
        self.buy('incomplete-history')
        self.assertEqual(self.sdk.call_count, writes)
        for _ in range(2):
            self.publish(net=0, orders=first_orders[::-1], trades=first_fills[::-1])
            self.assertEqual(self.history, original)

        self.assertEqual(manager.confirmed_realized_gross_pnl_on(self.at), total_gross)
        risk = manager.daily_risk_status
        self.assertEqual((risk['starting_capital'], risk['original_limit'], risk['percent']),
                         (100000, 5000, 5))
        self.assertEqual(trader.config['risk']['risk_per_trade_percent'], 5)
        self.assertIs(trader.strategy._last_completed_setup_hit_tp2(), prior_tp2)
        self.assertIsNone(self.journal.entry_block_reason())
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-two'}}
        writes = self.sdk.call_count
        self.buy('second')
        self.assertEqual(self.sdk.call_count, writes + 1)
        self.assertEqual(self.journal.state['entry_claim'], 'BUY:second')
        tag = self.journal.state['orders']['BUY:second']['request']['tag']
        row = recovery_row(tag, orderid='entry-two', uniqueorderid='entry-two-unique', status='complete',
                           filledshares='130', quantity='130', price='200.00',
                           updatetime=self.at.strftime('%d-%b-%Y %H:%M:%S'))
        fill = self.fill('entry-two', 'buy-two', 'BUY', 130, self.at)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'stop-two'}}
        self.publish(net=130, orders=(*first_orders, row), trades=(*first_fills, fill))
        self.assertEqual(self.history, original)
        self.assertIs(trader.strategy._cts_h_replay_state['tp2_adverse_ratchet_eligible'], prior_tp2)

    def assert_waiting_for_final_fill(self, order, *, bid=19995):
        self.publish_tp2(order, net=0)
        self.assertEqual([event.normalized_outcome for event in self.history], ['TP1'])
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
        count = self.sdk.call_count
        self.buy('too-early', bid=bid)
        self.assertEqual(self.sdk.call_count, count)

    def test_tp2_settles_once_and_enables_the_existing_prior_tp2_rule_after_restart(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        target = self.confirm_cancel_and_send_tp2()
        target.update(status='complete', filledshares='130')
        fill = self.fill('tp2-target', 'tp2-fill', 'SELL', 130, self.at) | {'fillprice': '205.00'}
        self.assert_waiting_for_final_fill(target, bid=20500)
        with self.assertLogs('myQuant.core.liveStrategy', 'INFO') as logs:
            self.publish_tp2(target, net=0, fills=(fill,))
            self.publish_tp2(target, net=0, fills=(fill,))
        events = [line for line in logs.output if '[LIVE EXIT HISTORY]' in line]
        self.assertEqual(len(events), 1)
        self.assertIn('gross_pnl=650.0 net_pnl=pending', events[0])
        self.assertEqual([event.normalized_outcome for event in self.history], ['TP1', 'TP2'])
        final = self.history[-1]
        self.assertEqual((final.is_final_exit, final.quantity, final.remaining_quantity, final.broker_order_ids),
                         (True, 130, 0, ('tp2-target',)))
        self.assertIsNone(final.pnl)
        self.assertIsNone(final.flatten_requested_reason)
        self.rebuild_and_open_second(target, fill, prior_tp2=True, total_gross=Decimal('942.50'))

    def test_ratchet_fill_owns_exit_reason_when_strategy_flatten_is_waiting(self):
        self.arm_ratchet()
        signal = TradingSignal(action='CLOSE', price=199, reason='Momentum Exit')
        with patch.object(self.trader.strategy, 'evaluate_tick', return_value=signal):
            self.tick(bid=19900, price=19900)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Momentum Exit')
        self.cancel.assert_called_with('restored-stop', 'STOPLOSS')
        self.ratchet.update(status='complete')
        child = self.sell_row(None, 'ratchet-child', self.at, status='complete', filled=130) | {
            'parentorderid': 'restored-stop', 'price': '199.00',
        }
        fill = self.fill('ratchet-child', 'stop-fill', 'SELL', 130, self.at) | {'fillprice': '199.00'}
        self.assert_waiting_for_final_fill(child)
        self.publish_tp2(child, net=0, fills=(fill,))
        self.publish_tp2(child, net=0, fills=(fill,))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertNotIn('BUY:entry:flatten', self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 4)
        self.assertEqual([event.normalized_outcome for event in self.history], ['TP1', 'RATCHET_STOP'])
        final = self.history[-1]
        self.assertEqual((final.raw_exit_reason, final.flatten_requested_reason, final.broker_order_ids),
                         ('TP1 ratchet protection', 'Momentum Exit', ('ratchet-child',)))
        self.assertEqual((final.quantity, final.remaining_quantity, final.exit_price, final.gross_pnl, final.pnl),
                         (130, 0, 199, -130, None))
        self.rebuild_and_open_second(child, fill, prior_tp2=False, total_gross=Decimal('162.50'))
