"""Exercise automatic reduce-only flatten through engine events and broker evidence."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock, call, patch

from myQuant.core.position_manager import PositionManager

from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.live_flatten import PARTIAL_BUY_EXIT
from myQuant.live.tp2_handoff import TargetHandoffState as State
from myQuant.live.trader import OperatorEngineEvent
from myQuant.tests.test_live_engine_tp1 import LiveEngineTp1Fixture
from myQuant.tests.test_live_engine_tp2 import LiveEngineTp2Fixture
from myQuant.tests.test_live_placement_journal import recovery_row


FLATTEN = 'BUY:entry:flatten'


class LiveEngineFlattenFixture(LiveEngineTp1Fixture):
    automatic_flatten = True

    def send_buy(self, flatten_reason=BSL_EXIT):
        def respond(payload):
            if payload['transactiontype'] == 'BUY':
                return self.respond(payload)
            saved = json.loads(self.journal.path.read_text())
            self.assertEqual(saved['orders'][FLATTEN]['phase'], 'UNKNOWN')
            self.assertEqual(saved['flatten']['reason'], flatten_reason)
            return {'status': True, 'data': {'orderid': 'flatten-order'}}

        self.sdk.side_effect = respond
        self.buy()

    def buy_unarmed(self):
        self.send_buy()
        self.entry = self.entry_row(130, 'complete')
        self.buy_fills = (self.fill('entry-order', 'buy-1', 'BUY', 130, self.at + timedelta(seconds=1)),)
        self.publish(net=130, orders=(self.entry,), trades=self.buy_fills)
        self.assertEqual(self.sdk.call_count, 1)

    def assert_flatten_order(self, quantity, price, *, status='open', filled=0):
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['transactiontype'], order['ordertype'], order['variety'], order['producttype']),
                         ('SELL', 'LIMIT', 'NORMAL', 'INTRADAY'))
        self.assertEqual((order['quantity'], Decimal(order['price'])), (str(quantity), Decimal(price)))
        return self.sell_row(order['ordertag'], 'flatten-order', self.at, status=status,
                             quantity=quantity, filled=filled) | {'price': price}


class LiveEngineSequentialBuyTests(LiveEngineFlattenFixture, unittest.TestCase):
    SECOND = 'BUY:second'

    def open_journal(self):
        journal = IntentJournal(self.path, account_id='CLIENT', run_profile='STREAM_LIVE',
                                authorization_id='test', allow_second_entry=True)
        self.addCleanup(journal.close)
        self.trader.intent_journal = journal
        return journal

    def close_first(self, *, exit_price):
        self.trader._stop_after_flatten = False
        self.send_buy(flatten_reason=PARTIAL_BUY_EXIT)
        working = self.entry_row(65, 'open')
        first = self.fill('entry-order', 'first-buy-partial', 'BUY', 65, self.at)
        self.publish(net=65, orders=(working,), trades=(first,))
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.buy('too-early')
        self.assertIn('not completed', self.journal.entry_block_reason())
        self.sdk.assert_called_once()

        settled = working | {'status': 'complete', 'filledshares': '130'}
        racing = self.fill('entry-order', 'first-buy-racing', 'BUY', 65, self.at)
        self.publish(net=130, orders=(settled,), trades=(first,))
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.sdk.assert_called_once()
        self.tick(bid=int(Decimal(exit_price) * 100))
        self.publish(net=130, orders=(settled,), trades=(first, racing))
        sold = self.assert_flatten_order(130, exit_price, status='complete', filled=130)
        exit_fill = self.fill('flatten-order', 'first-sell', 'SELL', 130, self.at) | {'fillprice': exit_price}
        self.first_orders = (settled, sold)
        self.first_fills = (first, racing, exit_fill)
        self.publish_first()
        self.assertEqual(self.sdk.call_count, 2)
        self.assertIsNone(self.trader.active_position_id)
        self.assertIsNone(self.journal.entry_block_reason())
        return self.journal.state['orders']['BUY:entry']['completed_at']

    def publish_first(self):
        self.publish(net=0, orders=self.first_orders, trades=self.first_fills)

    def reopen_execution_ledger(self):
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        manager = PositionManager(self.trader.position_manager.config, self.trader.capital, contract_lot_size=65)
        manager._save_checkpoint = Mock()
        self.trader.position_manager = self.trader.strategy.position_manager = manager
        self.trader.active_position_id = None
        self.reattach()
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        return manager

    def test_second_buy_recovers_after_timeout_and_history_replay_preserves_both_trades(self):
        first_completed_at = self.close_first(exit_price='190')
        first_risk = self.trader.position_manager.daily_risk_status
        self.assertEqual((first_risk['starting_capital'], first_risk['remaining']), (100000, 3593.65))

        self.at += timedelta(seconds=self.trader.config['feed_health']['max_reconciliation_staleness_sec'] + 1)
        self.buy('stale')
        self.assertEqual(self.sdk.call_count, 2)
        with patch.object(self.service, '_last_capital_read', float('-inf')):
            self.service._read_capital_once()
        self.drain()
        self.publish(net=0, orders=(), trades=())
        self.buy('missing-first-history')
        self.assertEqual(self.sdk.call_count, 2)
        self.publish_first()

        self.sdk.side_effect = TimeoutError
        self.buy('second')
        self.assertEqual(self.sdk.call_count, 3)
        orders = self.journal.state['orders']
        self.assertEqual(orders[self.SECOND]['phase'], 'UNKNOWN')
        self.assertEqual(orders[FLATTEN]['entry_intent_id'], 'BUY:entry')
        self.assertEqual(orders['BUY:entry']['completed_at'], first_completed_at)
        self.buy('while-second-unknown')
        self.assertEqual(self.sdk.call_count, 3)

        manager = self.reopen_execution_ledger()
        self.publish_first()
        self.assertEqual(manager.confirmed_realized_gross_pnl_on(self.at), Decimal('-1300'))
        self.assertFalse(manager.positions)

        second_tag = orders[self.SECOND]['request']['tag']
        second = recovery_row(second_tag, orderid='entry-two', uniqueorderid='entry-two-unique',
                              status='complete', filledshares='130', quantity='130', price='200.00',
                              updatetime=self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'))
        second_fill = self.fill('entry-two', 'second-buy', 'BUY', 130, self.at) | {'fillprice': '198.00'}
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'second-stop'}}
        all_orders = (*self.first_orders, second)
        all_fills = (*self.first_fills, second_fill)
        self.publish(net=130, orders=all_orders, trades=all_fills)
        self.tick()
        stop_payload = self.sdk.call_args.args[0]
        self.assertEqual((stop_payload['quantity'], Decimal(stop_payload['triggerprice'])), ('130', Decimal('186')))
        armed = self.sell_row(stop_payload['ordertag'], 'second-stop', self.at, status='trigger pending') | {
            'ordertype': 'STOPLOSS_LIMIT', 'variety': 'STOPLOSS', 'triggerprice': '186', 'price': '185',
        }
        for _ in range(2):
            self.publish(net=130, orders=(*all_orders, armed), trades=all_fills)
        self.assertEqual(list(manager.positions), ['entry-two'])
        self.assertEqual(manager.positions['entry-two'].confirmed_average_price, Decimal('198'))
        self.assertEqual(len(manager.confirmed_executions), 4)
        self.assertEqual(manager.confirmed_realized_gross_pnl_on(self.at), Decimal('-1300'))
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.journal.state['orders'][f'{self.SECOND}:initial-bsl']['entry_intent_id'], self.SECOND)

        manager = self.reopen_execution_ledger()
        self.publish(net=130, orders=(second, armed), trades=(second_fill,))
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.assertEqual(manager.confirmed_executions, ())
        self.publish(net=130, orders=(*all_orders, armed)[::-1], trades=all_fills[::-1])
        self.assertEqual(list(manager.positions), ['entry-two'])
        self.assertEqual(manager.positions['entry-two'].current_quantity, 130)
        self.assertEqual(manager.confirmed_realized_gross_pnl_on(self.at), Decimal('-1300'))
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.sdk.call_count, 4)

        child = self.sell_row(None, 'second-child', self.at, status='complete', filled=130) | {
            'parentorderid': 'second-stop', 'price': '185',
        }
        end = self.fill('second-child', 'second-sell', 'SELL', 130, self.at) | {'fillprice': '185.00'}
        self.publish(net=0, orders=(*all_orders, armed | {'status': 'complete'}, child), trades=(*all_fills, end))
        state = self.journal.state
        self.assertEqual(state['orders']['BUY:entry']['completed_at'], first_completed_at)
        self.assertIn('completed_at', state['orders'][self.SECOND])
        self.assertEqual(manager.confirmed_realized_gross_pnl_on(self.at), Decimal('-2990'))
        self.assertEqual(manager.daily_risk_status['remaining'], 1798.67)
        self.assertIn('Both offline BUY', self.journal.entry_block_reason())
        self.buy('third')
        self.assertEqual(self.sdk.call_count, 4)

    def test_session_trade_limit_uses_broker_fills_even_if_strategy_counter_is_empty(self):
        self.close_first(exit_price='190')
        self.trader.config['risk']['max_positions_per_day'] = 1
        self.trader.strategy.daily_stats['trades_today'] = 0
        with self.assertLogs('myQuant.live.live_entry_protection', 'WARNING') as logs:
            self.buy('second')
        self.assertIn('Session trade count limit reached', '\n'.join(logs.output))
        self.assertNotIn(self.SECOND, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)

    def test_daily_halt_blocks_second_buy_after_first_trade_is_flat_and_settled(self):
        self.close_first(exit_price='160')
        risk = self.trader.position_manager.daily_risk_status
        self.assertTrue(risk['warning'] and risk['paused'])
        self.assertEqual(risk['remaining'], 0)
        self.assertEqual(self.trader._completion_blockers(self.at), ())
        self.buy('second')
        self.assertNotIn(self.SECOND, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)


class LiveEngineFlattenTests(LiveEngineFlattenFixture, unittest.TestCase):
    def test_gap_through_initial_bsl_sells_at_bid_and_waits_for_verified_flatness(self):
        self.buy_unarmed()
        with self.assertLogs('myQuant.live.live_flatten', 'INFO') as logs:
            self.tick(bid=18000)
            self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
            self.assertEqual(self.sdk.call_count, 2)
            self.assertTrue(self.service._pending)
            row = self.assert_flatten_order(130, '180', status='complete', filled=130)
            first = self.fill('flatten-order', 'exit-first', 'SELL', 65, self.at) | {'fillprice': '180.00'}
            self.publish(net=0, orders=(self.entry, row), trades=(*self.buy_fills, first))
            self.assertTrue(self.trader.is_running)
            self.assertIsNotNone(self.journal.state['flatten'])
            self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
            last = self.fill('flatten-order', 'exit-last', 'SELL', 65, self.at) | {'fillprice': '180.00'}
            trades = (*self.buy_fills, first, last)
            with self.assertLogs('myQuant.live.execution_journal', 'INFO') as completion:
                self.publish(net=0, orders=(self.entry, row), trades=trades)
                settled_at = self.at
                saved = self.journal.state['orders']['BUY:entry']['completed_at']
                self.publish(net=0, orders=(self.entry, row), trades=trades)
            stamps = [line for line in completion.output if '[LIVE TRADE COMPLETE]' in line]
            self.assertEqual(len(stamps), 1)
            self.assertEqual(datetime.fromisoformat(saved), settled_at)
        log = '\n'.join(logs.output)
        self.assertIn('event=placement', log)
        self.assertIn('state=FLAT', log)
        self.assertFalse(self.trader.is_running)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertFalse(self.trader.strategy.in_position)
        self.assertEqual(self.sdk.call_count, 2)
        risk = self.journal.state['daily_risk']
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        self.publish(net=0, orders=(self.entry, row), trades=trades)
        self.assertEqual(self.journal.state['orders']['BUY:entry']['completed_at'], saved)
        self.assertEqual(self.journal.state['daily_risk'], risk)
        self.assertEqual(self.sdk.call_count, 2)
        self.assertIn('one-use', self.journal.entry_block_reason())

    def test_reopened_unstamped_trade_requires_its_terminal_broker_orders(self):
        self.buy_unarmed()
        self.tick(bid=18000)
        row = self.assert_flatten_order(130, '180', status='complete', filled=130)
        fill = self.fill('flatten-order', 'exit-1', 'SELL', 130, self.at) | {'fillprice': '180.00'}
        trades = (*self.buy_fills, fill)
        with patch.object(self.trader, '_record_live_trade_completion'):
            # Reproduce a journal written before completion timestamps existed.
            self.publish(net=0, orders=(self.entry, row), trades=trades)
        self.assertEqual(self.trader._completion_blockers(self.at), ())
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()

        self.publish(net=0, orders=(), trades=())
        self.assertIsNotNone(self.trader.broker_account_view(self.at))
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.publish(net=0, orders=(self.entry, row), trades=trades)
        completed_at = self.journal.state['orders']['BUY:entry']['completed_at']
        self.assertEqual(datetime.fromisoformat(completed_at), self.at)
        self.assertEqual(self.sdk.call_count, 2)

    def test_late_buy_fill_must_settle_and_have_a_current_bid_before_flatten_sell(self):
        self.send_buy(flatten_reason=PARTIAL_BUY_EXIT)
        open_row = self.entry_row(65, 'open')
        first = self.fill('entry-order', 'buy-1', 'BUY', 65, self.at)
        self.publish(net=65, orders=(open_row,), trades=(first,))
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertEqual(self.journal.state['flatten']['reason'], PARTIAL_BUY_EXIT)
        self.tick(bid=18000)
        self.assertEqual(self.sdk.call_count, 1)

        complete = self.entry_row(130, 'complete')
        later = self.fill('entry-order', 'buy-2', 'BUY', 65, self.at + timedelta(seconds=1))
        self.publish(net=130, orders=(complete,), trades=(first,))
        self.publish(net=130, orders=(complete,), trades=(first, later))
        self.assertEqual(self.sdk.call_count, 1)
        self.tick(bid=17900)
        self.assertEqual(self.sdk.call_count, 2)
        self.assert_flatten_order(130, '179')
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')

    def test_cutoff_cancels_armed_stop_then_flattens_at_the_next_usable_bid(self):
        self.arm_initial()
        times = self.trader.strategy.get_effective_session_times
        times.return_value = (times.return_value[0], self.at.astimezone(IST).time())
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertEqual(self.sdk.call_count, 2)
        self.snapshot()
        self.assertEqual(self.sdk.call_count, 2)
        self.stop['status'] = 'cancelled'
        self.at += timedelta(seconds=3)
        self.snapshot()
        self.assertEqual(self.sdk.call_count, 2)
        self.tick(bid=19400)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(130, '194')
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

    def test_released_stop_child_keeps_slot_until_its_partial_fills_settle(self):
        self.arm_initial()
        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        sold = self.fill('stop-child', 'stop-fill', 'SELL', 65, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=65, fills=(sold,))
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.tick(bid=18200)
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()
        child['status'] = 'cancelled'
        self.snapshot(child, net=65, fills=(sold,))
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '182')

    def test_missing_trade_book_retries_and_resolves_the_stop_cancel_race(self):
        self.arm_initial()
        verified = self.trader.broker_account_view(self.at)
        self.trader.request_flatten('Operator Flatten')
        self.drain()
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertFalse(self.journal.state['cancellations']['stop-parent']['resolved'])

        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, status='cancelled', filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        sold = self.fill('stop-child', 'racing-sell', 'SELL', 65, self.at) | {'fillprice': '187.00'}
        orders = (self.entry, self.stop, child)
        self.publish(net=65, orders=orders, trades=None)
        status = self.trader.broker_account_status(self.at)
        self.assertIsNone(status.execution_view)
        self.assertIs(status.last_verified, verified)
        summary = status.summary()
        self.assertEqual((summary['verified'], summary['current'], summary['observed_at']),
                         (False, True, status.observation.as_of.isoformat()))
        self.assertEqual(summary['positions'][0]['net_quantity'], 65)
        self.assertTrue(self.service._pending)

        self.tick(bid=18600)
        self.assertFalse(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(self.sdk.call_count, 2)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])

        read_with_missing_trades = self.read.side_effect
        self.read.side_effect = lambda at: read_with_missing_trades(at) | {'trades': (*self.buy_fills, sold)}
        self.at += timedelta(seconds=1)
        self.service._read_once()  # The queued retry is the only refresh request.
        self.drain()
        self.assertTrue(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(self.trader.broker_account_view(self.at).positions[0].net_quantity, 65)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '186')
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

    def test_first_observation_of_terminal_partial_stop_still_flattens_after_rebound(self):
        self.arm_initial()
        self.tick(bid=19500)
        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, status='cancelled', filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        sold = self.fill('stop-child', 'stop-fill', 'SELL', 65, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=65, fills=(sold,))
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '195')

    def test_lost_ack_recovers_same_exit_and_terminal_remainder_requires_review(self):
        self.buy_unarmed()
        self.sdk.side_effect = TimeoutError
        self.tick(bid=18000)
        row = self.assert_flatten_order(130, '180', status='cancelled', filled=65)
        saved = self.journal.state['orders'][FLATTEN]
        self.assertEqual(saved['phase'], 'UNKNOWN')
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()
        self.tick(bid=17900)
        self.publish(net=130, orders=(self.entry,), trades=self.buy_fills)
        self.assertEqual(self.journal.state['orders'][FLATTEN], saved)
        self.assertEqual(self.sdk.call_count, 2)
        fill = self.fill('flatten-order', 'exit-1', 'SELL', 65, self.at) | {'fillprice': '180.00'}
        with self.assertLogs('myQuant.live.live_flatten', 'WARNING') as logs:
            self.publish(net=65, orders=(self.entry, row), trades=(*self.buy_fills, fill))
            self.tick(bid=17800)
        self.assertIn('state=REVIEW', '\n'.join(logs.output))
        self.assertEqual(self.journal.state['orders'][FLATTEN]['phase'], 'TERMINAL')
        self.assertEqual(self.journal.state['orders'][FLATTEN]['order_id'], 'flatten-order')
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertEqual(self.sdk.call_count, 2)

    def test_operator_stop_settles_working_tp1_before_flattening_the_remainder(self):
        self.arm_initial()
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target()
        self.snapshot(target)
        self.trader._engine_events.put(OperatorEngineEvent(command='STOP', reason='Operator Stop'))
        self.drain()
        self.trader._process_clock_event(self.at)
        self.assertIs(self.tp1, State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel.call_args, call('tp1-target', 'NORMAL'))
        self.assertEqual(self.sdk.call_count, 3)
        self.tick(bid=20100)
        target['status'] = 'cancelled'
        self.snapshot(target)
        self.assertEqual(self.sdk.call_count, 4)
        self.assert_flatten_order(130, '201')


class LiveStrategyExitFlattenTests(LiveEngineFlattenFixture, unittest.TestCase):
    trailing_and_cts = True

    def arm_trailing(self):
        self.arm_initial()
        self.tick(price=20295, bid=20100)
        self.assertNotIn('trailing_trigger', self.journal.state['orders']['BUY:entry'])
        self.tick(price=20300, bid=20100)
        self.assertEqual(Decimal(self.journal.state['orders']['BUY:entry']['trailing_trigger']), 195)
        self.tick(price=20400, bid=20100)
        self.assertEqual(Decimal(self.journal.state['orders']['BUY:entry']['trailing_trigger']), 196)

    def test_trailing_uses_a_trusted_price_and_flattens_at_the_bid_after_stop_settlement(self):
        self.arm_trailing()
        self.tick(price=0, bid=19500)
        self.tick(price=19605, bid=19595)
        self.assertIsNone(self.journal.state['flatten'])
        self.cancel.assert_not_called()
        self.tick(price=19600, bid=19595)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Trailing Stop')
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.stop.update(status='cancelled')
        self.snapshot()
        row = self.assert_flatten_order(130, '195.95', status='complete', filled=130)
        self.snapshot(row, net=0)
        self.assertIsNotNone(self.journal.state['flatten'])
        fill = self.fill('flatten-order', 'trail-fill', 'SELL', 130, self.at) | {'fillprice': '195.95'}
        self.snapshot(row, net=0, fills=(fill,))
        self.assertIsNone(self.trader.active_position_id)
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])

    def test_stop_fill_during_trailing_cancel_finishes_without_another_sell(self):
        self.arm_trailing()
        self.tick(price=19600, bid=19595)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.stop.update(status='complete')
        child = self.sell_row(None, 'stop-child', self.at, status='complete', filled=130) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        fill = self.fill('stop-child', 'racing-stop', 'SELL', 130, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=0)
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertEqual(self.sdk.call_count, 2)
        self.snapshot(child, net=0, fills=(fill,))
        self.assertEqual(self.sdk.call_count, 2)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])

    def test_restart_preserves_the_trailing_trigger_for_the_same_buy(self):
        self.arm_trailing()
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        manager = PositionManager(self.trader.position_manager.config, self.trader.capital, contract_lot_size=65)
        self.trader.position_manager = self.trader.strategy.position_manager = manager
        self.trader.active_position_id = None
        self.reattach()
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        self.snapshot()
        self.tick(price=19600, bid=19595)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Trailing Stop')
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

    def test_cts1_expires_without_a_tick_and_keeps_the_stop_until_a_usable_bid(self):
        self.arm_initial()
        entry_at = self.trader.position_manager.positions['entry-order'].entry_time
        self.at = entry_at + timedelta(seconds=73)
        self.snapshot()
        self.trader._process_clock_event(self.at)
        self.assertIsNone(self.journal.state['flatten'])
        self.at += timedelta(seconds=1)
        self.trader._process_clock_event(self.at)
        self.assertEqual(self.journal.state['flatten']['reason'], 'CTS1')
        self.cancel.assert_not_called()
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.tick(bid=20100)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.stop.update(status='cancelled')
        self.snapshot()
        self.assert_flatten_order(130, '201')

    def test_cts1_withdraws_target_and_waits_for_a_racing_partial_fill(self):
        self.trader.position_manager.first_trade_lots = 4
        self.arm_initial(quantity=260)
        entry_at = self.trader.position_manager.positions['entry-order'].entry_time
        self.at = entry_at + timedelta(seconds=69)
        self.snapshot(net=260)
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target(net=260, target_quantity=130)
        self.snapshot(target, net=260)
        self.at = entry_at + timedelta(seconds=75)
        self.trader._process_clock_event(self.at)
        self.assertEqual(self.journal.state['flatten']['reason'], 'CTS1')
        self.assertEqual(self.cancel.call_args_list, [call('stop-parent', 'STOPLOSS'), call('tp1-target', 'NORMAL')])
        self.assertEqual(self.sdk.call_count, 3)
        target.update(status='cancelled', filledshares='65')
        fill = self.fill('tp1-target', 'racing-tp1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(target, net=195)
        self.assertEqual(self.sdk.call_count, 3)
        self.tick(bid=19900)
        self.snapshot(target, net=195, fills=(fill,))
        self.assertEqual(self.sdk.call_count, 4)
        self.assert_flatten_order(195, '199')
        self.assertEqual(self.journal.state['orders'][FLATTEN]['request']['reason'], 'CTS1')


class LiveCts2FlattenTests(LiveEngineTp2Fixture, unittest.TestCase):
    automatic_flatten = True
    trailing_and_cts = True

    def test_cts2_uses_the_execution_time_that_completed_tp1(self):
        self.arm_ratchet()
        position = self.trader.position_manager.positions['entry-order']
        tp1_at = next(fill.executed_at for fill in self.trader.position_manager.confirmed_executions
                      if fill.order_id == 'tp1-target')
        self.assertGreater(tp1_at, position.entry_time)
        self.at = position.entry_time + timedelta(seconds=75)
        self.publish_tp2()
        self.trader._process_clock_event(self.at)
        self.assertIsNone(self.journal.state['flatten'])
        self.at = tp1_at + timedelta(seconds=75)
        with self.assertLogs('myQuant.live.live_entry_protection', 'INFO') as logs:
            self.trader._process_clock_event(self.at)
        self.assertEqual(self.journal.state['flatten']['reason'], 'CTS2')
        self.assertIn(f'started={tp1_at.isoformat()}', '\n'.join(logs.output))
        self.assertEqual(self.cancel.call_args_list, [call('stop-parent', 'STOPLOSS')])
        self.tick(bid=20100)
        self.assertEqual(self.cancel.call_args_list,
                         [call('stop-parent', 'STOPLOSS'), call('restored-stop', 'STOPLOSS')])
        self.ratchet.update(status='cancelled')
        self.publish_tp2()
        self.assertEqual(self.journal.state['orders'][FLATTEN]['request']['quantity'], 130)


class LiveEngineTp2FlattenTests(LiveEngineTp2Fixture, unittest.TestCase):
    automatic_flatten = True

    def test_ratchet_breach_during_tp2_preserves_objective_and_uses_late_fill_remainder(self):
        self.arm_ratchet()
        self.cancel_ratchet()
        target = self.confirm_cancel_and_send_tp2()
        self.publish_tp2(target)
        self.tick(bid=19800)
        self.assertIs(self.tp2, State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel.call_args, call('tp2-target', 'NORMAL'))
        self.assertEqual(self.sdk.call_count, 5)
        target.update(status='cancelled', filledshares='65')
        self.publish_tp2(target, net=65)
        self.assertEqual(self.sdk.call_count, 5)
        fill = self.fill('tp2-target', 'late-tp2', 'SELL', 65, self.at) | {'fillprice': '205.00'}
        self.tick(bid=20100)
        self.publish_tp2(target, net=65, fills=(fill,))
        self.assertEqual(self.sdk.call_count, 6)
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], Decimal(order['price']), order['ordertype']),
                         ('65', Decimal('201'), 'LIMIT'))
        self.assertEqual(self.tp2_handoff['decision'], 'PROTECT')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
