"""Full strategy exits and recovery of older SELLs through the live reference."""
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import call, patch

from myQuant.core.events import TradingSignal
from myQuant.live.bsl_protection import BslState
from myQuant.live.execution_contract import OrderKind, OrderRequest, Side
from myQuant.live.execution_journal import request_record
from myQuant.tests.test_live_engine_flatten import FLATTEN, LiveEngineFlattenFixture
from myQuant.tests.test_live_engine_tp1 import HANDOFF, INITIAL


REDUCE = 'BUY:entry:reduce'
RESTORE = f'{REDUCE}/restore'


class LiveStrategyCloseTests(LiveEngineFlattenFixture, unittest.TestCase):
    strategy_close = True

    def setUp(self):
        super().setUp()
        self.trader._stop_after_flatten = False

    @property
    def pending_close(self):
        return self.journal.state['orders']['BUY:entry'].get('strategy_close')

    def close_signal(self, *, reason='Momentum Exit', pre_tp1=False, price=19750, bid=19750):
        signal = TradingSignal(action='CLOSE', price=price / 100, reason=reason,
                               metadata={'pre_tp1_only': pre_tp1, 'close_fraction': 0.5})
        with patch.object(self.trader.strategy, 'evaluate_tick', return_value=signal):
            self.tick(price=price, bid=bid)

    def arm_target(self):
        self.trader.position_manager.first_trade_lots = 4
        self.arm_initial(quantity=260)
        self.cancel_initial()
        row = self.confirm_cancel_and_send_target(net=260, target_quantity=130)
        self.snapshot(row, net=260)
        return row

    def test_full_close_sells_one_lot_even_with_fraction_in_the_signal(self):
        self.arm_initial(quantity=65)
        self.close_signal()
        self.close_signal()
        self.assertEqual(self.journal.state['flatten']['reason'], 'Momentum Exit')
        self.assertTrue(self.journal.state['flatten']['require_fresh_bid'])
        self.assertIsNone(self.pending_close)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.stop.update(status='cancelled')
        self.snapshot(net=65)
        sell = self.assert_flatten_order(65, '197.50', status='complete', filled=65)
        self.snapshot(sell, net=0)
        self.assertIsNotNone(self.journal.state['flatten'])
        fill = self.fill('flatten-order', 'full-exit', 'SELL', 65, self.at) | {'fillprice': '197.50'}
        self.snapshot(sell, net=0, fills=(fill,))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.assertEqual(self.journal.state['orders'][FLATTEN]['request']['reason'], 'Momentum Exit')
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.sdk.call_count, 3)

    def test_full_close_precedes_new_tp1_and_keeps_stop_until_bid_is_fresh(self):
        self.arm_initial()
        self.close_signal(price=20200, bid=None)
        self.assertIsNotNone(self.journal.state['flatten'])
        self.cancel.assert_not_called()
        self.assertIs(self.protection.state, BslState.ARMED)
        self.tick(price=20205, bid=20200)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertNotIn('tp1_handoff', self.journal.state['orders'][INITIAL])
        self.stop.update(status='cancelled')
        self.snapshot()
        self.assert_flatten_order(130, '202')

    def test_stop_fill_during_cancellation_satisfies_full_close(self):
        self.arm_initial()
        self.close_signal()
        self.stop.update(status='complete')
        child = self.sell_row(None, 'stop-child', self.at, status='complete', filled=130) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        fill = self.fill('stop-child', 'stop-fill', 'SELL', 130, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=0)
        self.assertIsNotNone(self.journal.state['flatten'])
        self.snapshot(child, net=0, fills=(fill,))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)

    def test_pre_tp1_partial_fill_leaves_full_close_due_for_195(self):
        target = self.arm_target()
        self.close_signal(reason='Metric Exit: test', pre_tp1=True, bid=20050)
        self.assertTrue(self.pending_close['pre_tp1_only'])
        self.assertIsNone(self.journal.state['flatten'])
        self.assertEqual(self.cancel.call_args_list, [call('stop-parent', 'STOPLOSS')])
        self.at += timedelta(seconds=6)
        self.trader._process_clock_event(self.at)
        self.assertEqual(self.cancel.call_args, call('tp1-target', 'NORMAL'))
        target.update(status='cancelled', filledshares='65')
        fill = self.fill('tp1-target', 'racing-tp1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(target, net=195)
        self.assertIsNotNone(self.pending_close)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.tick(bid=19900)
        self.snapshot(target, net=195, fills=(fill,))
        self.assertIsNone(self.pending_close)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Metric Exit: test')
        self.assertNotIn(f'{HANDOFF}/restore', self.journal.state['orders'])
        self.assert_flatten_order(195, '199')

    def test_pre_tp1_close_survives_reopen_then_full_tp1_earns_ratchet(self):
        target = self.arm_target()
        self.close_signal(reason='Metric Exit: test', pre_tp1=True, bid=20050)
        queued = self.pending_close
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.pending_close, queued)
        self.reattach()
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        target.update(status='complete', filledshares='130')
        fill = self.fill('tp1-target', 'complete-tp1', 'SELL', 130, self.at) | {'fillprice': '202.00'}
        self.tick(bid=20050)
        self.snapshot(target, net=130, fills=(fill,))
        self.assertIsNone(self.pending_close)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        stop = self.restored_row(quantity=130, trigger='200.00', limit='199.00')
        self.snapshot(target, stop, net=130, fills=(fill,))
        self.assertIs(self.protection.state, BslState.ARMED)

    def test_unconditional_close_withdraws_tp1_and_sells_its_full_remainder(self):
        target = self.arm_target()
        self.close_signal(bid=20050)
        self.assertEqual(self.cancel.call_args, call('tp1-target', 'NORMAL'))
        target.update(status='complete', filledshares='130')
        fill = self.fill('tp1-target', 'complete-tp1', 'SELL', 130, self.at) | {'fillprice': '202.00'}
        self.snapshot(target, net=130, fills=(fill,))
        self.assert_flatten_order(130, '200.50')
        self.assertNotIn(f'{HANDOFF}/restore', self.journal.state['orders'])

    def test_early_failure_reduction_stays_shadow_and_severe_close_flattens(self):
        self.arm_initial()
        strategy = self.trader.strategy
        strategy.early_failure_execute = True
        strategy._active_position_management['high_atr_risk'] = True
        strategy._latest_exit_market_snapshot = {'exit_atr_pct_change_last3': -5.0}
        entry_at = self.trader.position_manager.positions['entry-order'].entry_time

        def evaluate(tick, **_):
            return strategy._check_early_failure_management(
                timestamp=tick.exchange_ts, current_price=tick.price,
            )

        self.at = entry_at + timedelta(seconds=44)
        with patch.object(strategy, 'evaluate_tick', side_effect=evaluate):
            with patch.object(strategy, '_early_failure_price_state', return_value=(-20.0, True)):
                with self.assertLogs('myQuant.core.liveStrategy.analysis', 'INFO') as logs:
                    self.tick(price=19750, bid=19750)
            self.assertIn('"execution_mode":"SHADOW"', '\n'.join(logs.output))
            self.assertFalse(strategy._active_position_management['reduce_applied'])
            self.assertNotIn('reduction', self.journal.state['orders']['BUY:entry'])
            self.assertIsNone(self.pending_close)
            self.cancel.assert_not_called()
            self.at = entry_at + timedelta(seconds=59)
            with patch.object(strategy, '_early_failure_price_state', return_value=(-40.0, True)):
                self.tick(price=19500, bid=19500)
        self.assertIn('CTS1-EARLY-EXIT', self.journal.state['flatten']['reason'])
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.stop.update(status='cancelled')
        self.snapshot()
        self.assert_flatten_order(130, '195')

    def test_full_close_lost_acknowledgement_recovers_the_same_sell_after_reopen(self):
        self.arm_initial()
        self.close_signal()
        saved = self.journal.state['flatten']
        respond = self.sdk.side_effect

        def timeout(payload):
            respond(payload)
            raise TimeoutError('response lost')

        self.sdk.side_effect = timeout
        self.stop.update(status='cancelled')
        self.snapshot()
        order = self.journal.state['orders'][FLATTEN]
        self.assertEqual(order['phase'], 'UNKNOWN')
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.journal.state['flatten'], saved)
        self.reattach()
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        self.snapshot()
        self.close_signal()
        self.assertEqual(self.sdk.call_count, 3)
        sell = self.sell_row(order['request']['tag'], 'flatten-order', self.at,
                             status='complete', filled=130) | {'price': '197.50'}
        fill = self.fill('flatten-order', 'recovered-close', 'SELL', 130, self.at) | {'fillprice': '197.50'}
        self.snapshot(sell, net=0, fills=(fill,))
        self.assertEqual(self.journal.state['orders'][FLATTEN]['order_id'], 'flatten-order')
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.assertEqual(self.sdk.call_count, 3)

    def test_untrusted_strategy_signal_does_not_cancel_protection(self):
        self.arm_initial()
        self.close_signal(price=0, bid=19750)
        self.assertIsNone(self.pending_close)
        self.assertIsNone(self.journal.state['flatten'])
        self.cancel.assert_not_called()

    def seed_legacy_reduction(self, *, submitted):
        self.trader.position_manager.first_trade_lots = 4
        self.arm_initial(quantity=260, additional_ids={RESTORE: 'reduction-stop'})
        at = self.at
        state = self.journal.state
        state['orders']['BUY:entry']['reduction'] = dict(
            at=at.isoformat(), reason='CTS1-EARLY-REDUCE', starting=260, keep=130, seconds=6,
            stop_intent=INITIAL, outcome=None,
        )
        state['orders'][INITIAL]['phase'] = 'TERMINAL'
        state['cancellations']['stop-parent'] = {'at': at.isoformat(), 'outcome': 'ACKNOWLEDGED', 'resolved': True}
        self.stop.update(status='cancelled')
        if submitted:
            request = OrderRequest(REDUCE, 'CLIENT', self.contract, Side.SELL, 130, OrderKind.LIMIT,
                                   at, Decimal('197.50'), reason='CTS1-EARLY-REDUCE', tag='Q000000000000000001')
            state['orders'][REDUCE] = dict(request=request_record(request), order_id='reduction-order',
                                           phase='ACKNOWLEDGED', submitted_at=at.isoformat())
        self.journal._save(state, required=True)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        if submitted:
            return self.sell_row('Q000000000000000001', 'reduction-order', at, quantity=130) | {'price': '197.50'}
        return None

    def test_old_plan_without_submission_restores_stop_without_new_partial_sell(self):
        self.seed_legacy_reduction(submitted=False)
        self.snapshot(net=260)
        self.tick(bid=19995)
        self.assertNotIn(REDUCE, self.journal.state['orders'])
        stop = self.restored_row(quantity=260, trigger='188.00', limit='187.00', order_id='reduction-stop')
        self.snapshot(stop, net=260)
        self.assertEqual(self.journal.state['orders']['BUY:entry']['reduction']['outcome'], 'RESTORED')
        self.assertEqual(self.sdk.call_count, 3)

    def test_full_close_withdraws_legacy_reduction_and_sells_confirmed_195(self):
        sell = self.seed_legacy_reduction(submitted=True)
        self.snapshot(sell, net=260)
        self.close_signal()
        self.assertEqual(self.cancel.call_args, call('reduction-order', 'NORMAL'))
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        sell.update(status='cancelled', filledshares='65')
        fill = self.fill('reduction-order', 'late-reduction', 'SELL', 65, self.at) | {'fillprice': '197.50'}
        self.snapshot(sell, net=195)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.tick(bid=19600)
        self.snapshot(sell, net=195, fills=(fill,))
        self.assertEqual(self.trader.strategy._active_position_management['reduction_confirmed_quantity'], 65)
        self.assertNotIn(RESTORE, self.journal.state['orders'])
        self.assert_flatten_order(195, '196')
