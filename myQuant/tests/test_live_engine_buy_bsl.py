"""Drive BUY and initial protection through real engine events with a mock SDK."""
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.core.position_manager import PositionManager
from myQuant.core.tick_gate import TickClassifier
from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BSL_EXIT, INITIAL_BSL_REJECTED, BslState
from myQuant.live.rehearsal import build_live_rehearsal
from myQuant.live.profiles.stream_live import BrokerExecutorNotEnabled
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.live.trader import get_strategy
from myQuant.tests.test_live_placement_journal import recovery_row
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture
from myQuant.utils.config_helper import validate_and_freeze_config
from myQuant.utils.contract_snapshot import parse_contract_snapshot


class LiveEngineBuyBslFixture(LiveSellFixture):
    buy_working_seconds = None
    tp1_working_seconds = None
    tp2_working_seconds = None
    automatic_flatten = False
    protective_sell_worker = False
    recheck_working_buy = False
    trailing_and_cts = False
    strategy_close = False
    bsl_arming_mode = 'IMMEDIATE'
    bsl_arming_distance = 6

    def setUp(self):
        super().setUp()
        trader = self.trader
        config = trader.config
        config['risk'].update(daily_loss_limit_percent=5.0, risk_per_trade_percent=5.0,
                              bsl_arming_mode=self.bsl_arming_mode,
                              bsl_arming_distance_points=self.bsl_arming_distance)
        trader.contract_snapshot = parse_contract_snapshot(config)
        trader.tick_classifier = TickClassifier(config)
        trader.source.connection_generation = 1
        trader._run_start_time = self.at
        trader._shutdown_requested = False
        trader._recovery_needs_operator = False
        trader.active_position_id = None
        trader.executor = BrokerExecutorNotEnabled()
        trader.feed_health_monitor.record_contract_snapshot_observation(as_of=self.at, trusted=True)

        # Keep open_long and its approved decision/first-fill callback intact.
        # Inject the deterministic decision after the strategy readiness boundary.
        trader.strategy = get_strategy(validate_and_freeze_config(config))
        trader.strategy.position_manager = trader.position_manager
        trader.strategy.observe_classified_tick = Mock()
        trader.strategy.get_entry_readiness = Mock(return_value=(True, ()))
        trader.strategy.get_effective_session_times = Mock(return_value=(time(9, 15), time(15, 25)))
        trader.strategy.evaluate_tick = self.evaluate
        trader.enqueue_executed_entry_telemetry = Mock()
        self.decision = None
        self.sequence = 0
        self.cancel = Mock(return_value={'status': True, 'data': {'orderid': 'entry-order'}})
        self.client = SimpleNamespace(placeOrderFullResponse=self.sdk, cancelOrder=self.cancel)
        self.reattach()
        trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.funds.side_effect = lambda at, **kwargs: CapitalObservation(Decimal('100000'), at)
        self.service._read_capital_once()
        self.drain()
        self.tick()
        required = config['feed_health']['min_consecutive_healthy_ticks_before_entry']
        for _ in range(required):
            self.tick()
        self.assertTrue(trader.feed_health_monitor.get_snapshot().entry_allowed)

    def reattach(self, gap='1', *, protective_price_floor=None, protective_modification_unavailable=None):
        self.trader._attach_live_risk(self.contract)
        self.trader._attach_live_entry_protection(
            self.client, stop_limit_gap=gap, buy_working_seconds=self.buy_working_seconds,
            tp1_working_seconds=self.tp1_working_seconds, tp2_working_seconds=self.tp2_working_seconds,
            automatic_flatten=self.automatic_flatten,
            protective_price_floor=protective_price_floor,
            protective_modification_unavailable=protective_modification_unavailable,
            protective_sell_worker=self.protective_sell_worker,
            recheck_working_buy=self.recheck_working_buy, trailing_and_cts=self.trailing_and_cts,
            strategy_close=self.strategy_close,
        )

    def evaluate(self, tick, *, entry_health, **kwargs):
        if self.decision is None:
            return None
        self.trader.strategy._pending_decision = self.decision
        self.decision = None
        return TradingSignal(
            action='BUY', price=tick.price, reason='offline BUY through initial BSL',
            metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                      'connection_generation': entry_health.connection_generation},
        )

    def tick(self, *, bid=19995, exchange_lag_ms=0, price=20000):
        self.enqueue_tick(bid=bid, exchange_lag_ms=exchange_lag_ms, price=price)
        self.drain()

    def enqueue_tick(self, *, bid=19995, exchange_lag_ms=0, price=20000):
        self.at += timedelta(seconds=1)
        self.sequence += 1
        stamp = int(self.at.timestamp() * 1000) - exchange_lag_ms
        bids = [] if bid is None else [{'flag': 1, 'price': bid, 'quantity': 260}]
        ask = 20005 if bid is None else max(20005, bid + 5)
        self.trader._enqueue_raw_tick_event({
            'source': 'BROKER_STREAM', 'instrument_token': self.contract.token, 'symbol': self.contract.symbol,
            'raw_price': price, 'raw_volume': self.sequence * 65, 'exchange_timestamp': stamp,
            'raw': {
                'token': self.contract.token, 'exchange_type': 2, 'subscription_mode': 3,
                'sequence_number': self.sequence, 'exchange_timestamp': stamp,
                'best_5_buy_data': bids,
                'best_5_sell_data': [{'flag': 0, 'price': ask, 'quantity': 260}],
            },
        }, self.contract.symbol)

    def buy(self, decision_id='entry', distance=12, lots=2, *, bid=19995):
        self.decision = EntryDecision(True, lots, distance, 'STANDARD', 'offline reference',
                                      {'entry_decision_id': decision_id})
        self.tick(bid=bid)

    def respond(self, request):
        state = json.loads(self.journal.path.read_text())
        if request['transactiontype'] == 'BUY':
            pending = state['orders']['BUY:entry']
            self.assertEqual(pending['phase'], 'UNKNOWN')
            self.assertEqual(pending['initial_protection'], {'distance': '12', 'limit_gap': '1'})
            self.assertEqual(state['daily_risk']['starting_capital'], 100000)
            order_id = 'entry-order'
        else:
            self.assertEqual(state['orders']['BUY:entry:initial-bsl']['phase'], 'UNKNOWN')
            order_id = 'stop-parent'
        return {'status': True, 'data': {'orderid': order_id}}

    def entry_row(self, filled, status, **changes):
        entry = self.journal.state['orders']['BUY:entry']
        return recovery_row(entry['request']['tag'], status=status, filledshares=str(filled),
                            quantity='130', price='200.00',
                            updatetime=self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S')) | changes

    def stop_row(self, quantity, *, limit='187'):
        action = self.journal.state['orders']['BUY:entry:initial-bsl']
        return self.sell_row(action['request']['tag'], 'stop-parent', self.at,
                             status='trigger pending', quantity=quantity) | {
            'ordertype': 'STOPLOSS_LIMIT', 'variety': 'STOPLOSS', 'price': limit, 'triggerprice': '188.00',
        }

    @property
    def protection(self):
        return self.trader._live_entry_protection.progress


class LiveEngineBuyBslTests(LiveEngineBuyBslFixture, unittest.TestCase):
    def test_complete_buy_arms_one_exact_stop_and_reports_first_fill_to_protection(self):
        self.sdk.side_effect = self.respond
        self.buy()
        self.assertIsNone(self.trader.active_position_id)
        self.assertFalse(self.trader.strategy.in_position)

        entry = self.entry_row(130, 'complete')
        fills = (self.fill('entry-order', 'buy-1', 'BUY', 130, self.at),)
        with self.assertLogs('myQuant.live.live_entry_protection', 'INFO') as logs:
            self.publish(net=130, orders=(entry,), trades=fills)
            self.assertIs(self.protection.state, BslState.PENDING)
            self.assertEqual(self.trader.active_position_id, 'entry-order')
            self.assertTrue(self.trader.strategy.in_position)
            stop = self.stop_row(130)
            self.publish(net=130, orders=(entry, stop | {'price': '186.95'}), trades=fills)
            self.assertIs(self.protection.state, BslState.PENDING)
            self.publish(net=130, orders=(entry, stop), trades=fills)
            self.assertIs(self.protection.state, BslState.ARMED)
        self.trader.enqueue_executed_entry_telemetry.assert_called_once_with('entry-order', 130)
        self.assertIn('fill_to_armed_ms=3000.0', '\n'.join(logs.output))
        self.assertEqual(self.sdk.call_count, 2)
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['variety'], order['quantity'], order['triggerprice'], order['price']),
                         ('STOPLOSS', '130', '188.00', '187.00'))
        self.cancel.assert_not_called()

    def test_empty_bid_blocks_buy_until_a_fresh_bid_and_new_signal(self):
        self.sdk.side_effect = self.respond
        reads = (self.read.call_count, self.funds.call_count)
        with self.assertLogs('myQuant.live.live_entry_protection', 'WARNING') as logs:
            self.buy('empty-bid', bid=None)
        self.assertIn('LIVE_BID_EMPTY', '\n'.join(logs.output))
        self.assertTrue(self.trader.feed_health_monitor.get_snapshot().entry_allowed)
        self.assertEqual(self.trader.last_price, 200)
        self.assertIsNone(self.journal.state['entry_claim'])
        self.assertEqual((self.read.call_count, self.funds.call_count), reads)
        self.sdk.assert_not_called()

        self.tick()
        self.sdk.assert_not_called()
        self.buy()
        self.sdk.assert_called_once()
        self.assertEqual(self.journal.state['entry_claim'], 'BUY:entry')
        self.assertEqual((self.read.call_count, self.funds.call_count), reads)

    def test_price_feed_can_stay_healthy_while_an_expired_bid_blocks_buy(self):
        max_age = self.trader.config['feed_health']['live_bid_max_age_sec']
        self.at += timedelta(seconds=max_age)
        reads = (self.read.call_count, self.funds.call_count)
        with self.assertLogs('myQuant.live.live_entry_protection', 'WARNING') as logs:
            self.buy(bid=19996)  # A fresh LTP with depth off the option's tick grid.
        self.assertIn('LIVE_BID_STALE', '\n'.join(logs.output))
        self.assertTrue(self.trader.feed_health_monitor.get_snapshot().entry_allowed)
        self.assertEqual(self.trader.last_price, 200)
        self.assertIsNone(self.journal.state['entry_claim'])
        self.assertEqual((self.read.call_count, self.funds.call_count), reads)
        self.sdk.assert_not_called()

    def test_isolated_bad_depth_does_not_discard_a_still_current_bid(self):
        self.sdk.side_effect = self.respond
        self.buy(bid=19996)
        self.assertEqual(self.trader.feed_health_monitor.get_snapshot().live_bid_reason,
                         'LIVE_BID_MALFORMED_BOOK')
        self.sdk.assert_called_once()
        self.assertEqual(self.journal.state['entry_claim'], 'BUY:entry')

    def test_risk_rejection_stops_before_any_sdk_write_or_entry_claim(self):
        self.buy(distance=42)
        self.sdk.assert_not_called()
        self.cancel.assert_not_called()
        self.assertIsNone(self.journal.state['entry_claim'])
        self.assertTrue(self.journal.state['daily_risk']['valuation_trusted'])

    def test_buy_plan_with_invalid_modeled_stop_gap_cannot_dispatch(self):
        self.reattach(gap='40')
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()
        with self.assertLogs('myQuant.live.live_entry_protection', 'WARNING') as logs:
            self.buy(lots=1)
        self.assertIn('Stop trigger-to-limit gap exceeds the NFO options range', '\n'.join(logs.output))
        self.sdk.assert_not_called()
        self.assertIsNone(self.journal.state['entry_claim'])

    def test_lost_buy_ack_blocks_another_buy_and_recovers_persisted_protection_after_reopen(self):
        self.sdk.side_effect = TimeoutError
        self.buy()
        original = self.entry_row(130, 'complete')
        fill = self.fill('entry-order', 'lost-ack-fill', 'BUY', 130, self.at)
        self.buy('duplicate')
        self.assertEqual(self.sdk.call_count, 1)
        self.assertIsNone(self.trader.active_position_id)
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach(gap='0.50')
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()
        self.tick()
        self.sdk.side_effect = self.respond
        self.publish(net=130, orders=(original | {'ordertag': 'unrelated'},), trades=(fill,))
        self.assertEqual(self.sdk.call_count, 1)
        self.publish(net=130, orders=(original,), trades=(fill,))
        self.assertEqual(self.sdk.call_count, 2)
        self.assertEqual(self.sdk.call_args.args[0]['price'], '187.00')
        self.assertIs(self.protection.state, BslState.PENDING)

    def test_fill_after_last_bid_waits_for_fresh_market_event(self):
        self.sdk.side_effect = self.respond
        self.buy()
        entry = self.entry_row(130, 'complete')
        later_fill = self.fill('entry-order', 'later-fill', 'BUY', 130, self.at + timedelta(seconds=1))
        self.publish(net=130, orders=(entry,), trades=(later_fill,))
        self.assertIs(self.protection.state, BslState.UNVERIFIED)
        self.assertEqual(self.sdk.call_count, 1)
        self.assertEqual(self.trader.active_position_id, 'entry-order')
        self.tick()
        self.assertEqual(self.sdk.call_count, 2)
        self.assertIs(self.protection.state, BslState.PENDING)

    def check_partial_cancel(self, late_fill):
        self.sdk.side_effect = self.respond
        self.buy()
        first_fill = self.fill('entry-order', 'partial', 'BUY', 65, self.at)
        self.publish(net=65, orders=(self.entry_row(65, 'open'),), trades=(first_fill,))
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertEqual(self.sdk.call_count, 1)
        self.assertIs(self.protection.state, BslState.UNPROTECTED)
        final_quantity = 130 if late_fill else 65
        final_row = self.entry_row(final_quantity, 'complete' if late_fill else 'cancelled')
        final_fills = (first_fill, self.fill('entry-order', 'racing', 'BUY', 65, self.at)) if late_fill else (first_fill,)
        self.tick()
        self.publish(net=final_quantity, orders=(final_row,), trades=final_fills)
        self.assertEqual(self.sdk.call_count, 2)
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], str(final_quantity))
        self.assertIs(self.protection.state, BslState.PENDING)
        self.publish(net=final_quantity, orders=(final_row, self.stop_row(final_quantity)), trades=final_fills)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.protection.quantity, final_quantity)
        self.cancel.assert_called_once()

    def test_partial_buy_cancels_the_remainder_and_arms_for_65(self):
        self.check_partial_cancel(late_fill=False)

    def test_late_buy_fill_during_cancel_expands_bsl_to_130(self):
        self.check_partial_cancel(late_fill=True)


class OfflineDelayedBslFixture(LiveEngineBuyBslFixture):
    automatic_flatten = True
    bsl_arming_mode = 'DELAYED'

    def buy_and_confirm(self, *, distance=None, fill_price='200.00', fill_after_bid=False):
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-order'}}
        self.buy(distance=distance)
        self.entry = self.entry_row(130, 'complete')
        fill_time = self.at + timedelta(seconds=1) if fill_after_bid else self.at
        self.fills = (self.fill('entry-order', 'buy-fill', 'BUY', 130, fill_time) | {'fillprice': fill_price},)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'stop-parent'}}
        self.publish(net=130, orders=(self.entry,), trades=self.fills)

    def assert_stop_prices(self, trigger, limit):
        self.assertEqual(self.sdk.call_count, 2)
        request = self.sdk.call_args.args[0]
        self.assertEqual((request['transactiontype'], request['variety'], request['quantity']),
                         ('SELL', 'STOPLOSS', '130'))
        self.assertEqual((Decimal(request['triggerprice']), Decimal(request['price'])),
                         (Decimal(trigger), Decimal(limit)))

    def recover_plan(self, *, mode, arming_distance, new_gap):
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.trader.config['risk'].update(bsl_arming_mode=mode, bsl_arming_distance_points=arming_distance)
        self.reattach(gap=new_gap)
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 1})
        self.drain()


class LiveEngineDelayedFixedBslTests(OfflineDelayedBslFixture, unittest.TestCase):
    def test_fixed_buy_arms_at_exactly_194_and_needs_broker_confirmation(self):
        self.buy_and_confirm()
        saved = json.loads(self.journal.path.read_text())['orders']['BUY:entry']['initial_protection']
        self.assertEqual(Decimal(saved['arming_distance']), Decimal(6))
        self.tick(bid=19405)
        self.sdk.assert_called_once()
        self.assertIs(self.protection.state, BslState.UNARMED)

        self.tick(bid=19400)
        self.assert_stop_prices('188', '187')
        self.assertIs(self.protection.state, BslState.PENDING)
        self.publish(net=130, orders=(self.entry, self.stop_row(130)), trades=self.fills)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.tick(bid=19500)
        self.assertEqual(self.sdk.call_count, 2)

    def test_arming_and_trigger_use_the_confirmed_fill_price(self):
        self.buy_and_confirm(fill_price='199.50')
        self.tick(bid=19355)
        self.assertIs(self.protection.state, BslState.UNARMED)
        self.sdk.assert_called_once()
        self.tick(bid=19350)
        self.assert_stop_prices('187.50', '186.50')

    def test_first_post_fill_bid_through_trigger_enters_flatten(self):
        self.buy_and_confirm(fill_after_bid=True)
        self.sdk.assert_called_once()
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}
        self.tick(bid=18750)
        self.assertEqual(self.sdk.call_count, 2)
        request = self.sdk.call_args.args[0]
        self.assertEqual((request['variety'], request['ordertype'], request['quantity'], Decimal(request['price'])),
                         ('NORMAL', 'LIMIT', '130', Decimal('187.50')))
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertNotIn('BUY:entry:initial-bsl', self.journal.state['orders'])

    def test_adaptive_enabled_keeps_immediate_arming_for_same_distance(self):
        self.trader.config['risk']['adaptive_stop_loss_enabled'] = True
        self.buy_and_confirm()
        plan = self.journal.state['orders']['BUY:entry']['initial_protection']
        self.assertNotIn('arming_distance', plan)
        self.assert_stop_prices('188', '187')

    def test_explicit_stop_override_arms_immediately(self):
        self.buy_and_confirm(distance=9)
        plan = self.journal.state['orders']['BUY:entry']['initial_protection']
        self.assertNotIn('arming_distance', plan)
        self.assert_stop_prices('191', '190')

    def test_reopen_preserves_delayed_plan_after_current_settings_change(self):
        self.buy_and_confirm()
        saved = self.journal.state['orders']['BUY:entry']['initial_protection']
        self.recover_plan(mode='IMMEDIATE', arming_distance=3, new_gap='0.50')
        self.trader._attach_live_entry_protection(
            self.client, stop_limit_gap='1', tp1_working_seconds=6, automatic_flatten=True,
        )
        with self.assertRaisesRegex(ValueError, 'requires automatic Flatten'):
            self.trader._attach_live_entry_protection(self.client, stop_limit_gap='1')
        self.assertEqual(self.journal.state['orders']['BUY:entry']['initial_protection'], saved)
        self.tick(bid=19405)
        self.assertIs(self.protection.state, BslState.UNARMED)
        self.sdk.assert_called_once()
        self.tick(bid=19400)
        self.assert_stop_prices('188', '187')

    def test_legacy_plan_retains_immediate_arming_on_reopen_in_delayed_mode(self):
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-order'}}
        self.buy(distance=12)
        self.assertEqual(self.journal.state['orders']['BUY:entry']['initial_protection'],
                         {'distance': '12', 'limit_gap': '1'})
        self.recover_plan(mode='DELAYED', arming_distance=6, new_gap='0.50')
        self.entry = self.entry_row(130, 'complete')
        self.fills = (self.fill('entry-order', 'buy-fill', 'BUY', 130, self.at),)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'stop-parent'}}
        self.publish(net=130, orders=(self.entry,), trades=self.fills)
        self.tick(bid=19995)
        self.assert_stop_prices('188', '187')

    def test_gui_rehearsal_keeps_immediate_interlock(self):
        with self.assertRaisesRegex(ValueError, 'GUI rehearsal requires immediate BSL'):
            build_live_rehearsal(self.trader.config)

class LiveInitialBslRejectionTests(OfflineDelayedBslFixture, unittest.TestCase):
    STOP = 'BUY:entry:initial-bsl'
    FLATTEN = 'BUY:entry:flatten'

    def test_definitive_refusal_persists_one_exit_and_reconciles_it_after_reopen(self):
        self.trader._stop_after_flatten = False
        self.buy_and_confirm()
        self.tick(bid=19405)
        self.sdk.assert_called_once()
        self.assertIs(self.protection.state, BslState.UNARMED)

        self.sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        with self.assertLogs('myQuant.live', 'WARNING') as logs:
            self.tick(bid=19400)
        output = '\n'.join(logs.output)
        self.assertIn('error_code=AB1008 remaining=130 broker_verified=True action=FLATTEN', output)
        self.assertIn('Awaiting broker confirmation after the initial stop rejection', output)
        self.assert_stop_prices('188', '187')
        self.assertEqual(self.journal.state['orders'][self.STOP]['phase'], 'TERMINAL')
        objective = self.journal.state['flatten']
        self.assertEqual(objective['reason'], INITIAL_BSL_REJECTED)

        self.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
        self.drain()
        self.tick(bid=19370)
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}
        self.tick(bid=None)
        with self.assertLogs('myQuant.live.live_flatten', 'WARNING') as logs:
            self.publish(net=130, orders=(self.entry,), trades=self.fills)
        self.assertIn('Awaiting a fresh executable bid', '\n'.join(logs.output))
        self.assertEqual(self.sdk.call_count, 2)
        self.assertEqual(self.journal.state['flatten'], objective)

        self.tick(bid=19380)
        request = self.sdk.call_args.args[0]
        self.assertEqual((request['transactiontype'], request['ordertype'], request['variety'],
                          int(request['quantity']), Decimal(request['price'])),
                         ('SELL', 'LIMIT', 'NORMAL', 130, Decimal('193.80')))
        order = self.sell_row(request['ordertag'], 'flatten-order', self.at, filled=65) | {'price': '193.80'}
        first = self.fill('flatten-order', 'fallback-1', 'SELL', 65, self.at) | {'fillprice': '193.80'}
        self.publish(net=65, orders=(self.entry, order), trades=(*self.fills, first))
        self.assertIsNone(self.trader.strategy.last_exit_pattern_event)

        self.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
        self.drain()
        manager = PositionManager(self.trader.position_manager.config, self.trader.capital, contract_lot_size=65)
        manager._save_checkpoint = Mock()
        self.trader.position_manager = self.trader.strategy.position_manager = manager
        self.trader.active_position_id = None
        self.trader._flatten_reason = None
        self.recover_plan(mode='DELAYED', arming_distance=6, new_gap='1')
        self.assertEqual(self.journal.state['flatten'], objective)
        self.trader._flatten_reason = self.journal.state['flatten']['reason']
        self.assertEqual(manager.confirmed_executions, ())
        self.assertEqual(self.journal.state['orders'][self.FLATTEN]['order_id'], 'flatten-order')
        for _ in range(2):
            self.publish(net=65, orders=(self.entry, order), trades=(*self.fills, first))
        self.assertEqual(self.sdk.call_count, 3)
        remaining, = self.trader.broker_account_view(self.at).positions
        self.assertEqual(remaining.net_quantity, 65)
        self.assertEqual(len(manager.confirmed_executions), 2)
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])

        order.update(status='complete', filledshares='130')
        self.publish(net=0, orders=(self.entry, order), trades=(*self.fills, first))
        self.assertIsNone(self.trader.strategy.last_exit_pattern_event)
        self.assertEqual(self.journal.state['flatten'], objective)
        last = self.fill('flatten-order', 'fallback-2', 'SELL', 65, self.at) | {'fillprice': '193.80'}
        self.publish(net=0, orders=(self.entry, order), trades=(*self.fills, first, last))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])
        event, = self.trader.strategy.exit_pattern_history
        self.assertEqual((event.normalized_outcome, event.quantity, event.gross_pnl, event.broker_order_ids),
                         ('BSL_REJECTED', 130, -806.0, ('flatten-order',)))
        self.assertEqual(self.sdk.call_count, 3)
        self.cancel.assert_not_called()

    def test_broker_book_rejects_acknowledged_stop_and_failed_fallback_stays_in_review(self):
        self.buy_and_confirm()
        self.tick(bid=19400)
        self.assertIs(self.protection.state, BslState.PENDING)
        self.assertIsNone(self.journal.state['flatten'])
        stop = self.stop_row(130) | {'status': 'rejected'}
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1006', 'data': None}
        with self.assertLogs('myQuant.live.live_flatten', 'WARNING') as logs:
            self.publish(net=130, orders=(self.entry, stop), trades=self.fills)
            self.publish(net=130, orders=(self.entry, stop), trades=self.fills)
        self.assertIn('state=REVIEW reason=Initial BSL rejected remaining=130', '\n'.join(logs.output))
        self.assertEqual(self.journal.state['flatten']['reason'], INITIAL_BSL_REJECTED)
        self.assertEqual(self.journal.state['orders'][self.STOP]['phase'], 'TERMINAL')
        self.assertEqual(self.journal.state['orders'][self.FLATTEN]['phase'], 'TERMINAL')
        self.assertIsNone(self.trader.strategy.last_exit_pattern_event)
        self.assertEqual(self.sdk.call_count, 3)
        self.cancel.assert_not_called()

    def test_missing_stop_reply_keeps_the_sell_slot_until_the_same_stop_is_armed(self):
        self.buy_and_confirm()
        self.sdk.side_effect = TimeoutError
        self.tick(bid=19400)
        self.assertEqual(self.journal.state['orders'][self.STOP]['phase'], 'UNKNOWN')
        self.publish(net=130, orders=(self.entry,), trades=self.fills)
        self.tick(bid=19380)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertEqual(self.sdk.call_count, 2)

        self.publish(net=130, orders=(self.entry, self.stop_row(130)), trades=self.fills)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()


class LiveEngineDelayedBslTriggerBoundaryTests(OfflineDelayedBslFixture, unittest.TestCase):
    bsl_arming_distance = 12

    def test_arming_level_at_trigger_falls_back_to_immediate(self):
        self.buy_and_confirm()
        self.assert_stop_prices('188', '187')


class LiveEngineWorkingBuyPermissionTests(LiveEngineBuyBslFixture, unittest.TestCase):
    buy_working_seconds = 6
    automatic_flatten = True
    recheck_working_buy = True

    def setUp(self):
        self.permission = True
        self.permission_checks = []
        super().setUp()

    def evaluate(self, tick, *, entry_health, working_entry=None):
        if working_entry is None:
            return super().evaluate(tick, entry_health=entry_health)
        self.permission_checks.append(working_entry)
        if entry_health.entry_allowed:
            working_entry.allowed = self.permission
            if self.permission is False:
                working_entry.reason = 'AVOID_CHANGED_METRIC'

    def start_buy(self, *, partial=True):
        previous_entry = self.at - timedelta(minutes=10)
        self.trader.strategy.entry_permission_engine.set_last_entry_reference(
            entry_time=previous_entry, entry_price=200.0,
        )
        self.sdk.side_effect = self.respond
        self.buy()
        deadline = self.at + timedelta(seconds=self.buy_working_seconds)
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}
        fills = (self.fill('entry-order', 'first-fill', 'BUY', 65, self.at),) if partial else ()
        quantity = 65 if partial else 0
        row = self.entry_row(quantity, 'open')
        self.publish(net=quantity, orders=(row,), trades=fills)
        self.cancel.assert_not_called()
        self.sdk.assert_called_once()
        return row, fills, previous_entry, deadline

    def test_allowed_partial_buy_keeps_limit_outside_the_market_and_can_complete(self):
        row, first, previous_entry, _ = self.start_buy()
        original = self.journal.state['orders']['BUY:entry']
        self.tick(bid=20025)  # Best ask is ₹200.30, above the ₹200 BUY limit.
        check, = self.permission_checks
        self.assertIs(check.allowed, True)
        self.assertEqual((check.lots, check.previous_entry_time), (2, previous_entry))
        self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)
        self.assertEqual(self.journal.state['orders']['BUY:entry'], original)
        self.assertIs(self.protection.state, BslState.UNPROTECTED)
        self.cancel.assert_not_called()
        self.sdk.assert_called_once()

        terminal = row | {'status': 'complete', 'filledshares': '130'}
        second = self.fill('entry-order', 'second-fill', 'BUY', 65, self.at + timedelta(seconds=1))
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'stop-parent'}}
        self.publish(net=130, orders=(terminal,), trades=(*first, second))
        self.tick()
        self.cancel.assert_not_called()
        self.assertEqual(self.journal.state['orders']['BUY:entry:initial-bsl']['request']['quantity'], 130)
        self.assertIsNone(self.journal.state['flatten'])

    def test_permission_block_at_the_same_price_flattens_every_racing_buy_fill(self):
        row, first, _, _ = self.start_buy()
        self.tick(bid=20025)
        self.assertIs(self.permission_checks[-1].allowed, True)

        self.permission = False
        self.cancel.side_effect = TimeoutError
        with self.assertLogs('myQuant.live.live_entry_protection', 'WARNING') as logs:
            self.tick(bid=20025)
        self.assertIs(self.permission_checks[-1].allowed, False)
        self.assertIn('AVOID_CHANGED_METRIC', '\n'.join(logs.output))
        objective = self.journal.state['flatten']
        self.assertIn('AVOID_CHANGED_METRIC', objective['reason'])
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')

        self.permission = True
        terminal = row | {'status': 'complete', 'filledshares': '130'}
        racing = self.fill('entry-order', 'racing-fill', 'BUY', 65, self.at + timedelta(seconds=1))
        self.publish(net=130, orders=(terminal,), trades=first)
        self.assertFalse(self.journal.state['cancellations']['entry-order']['resolved'])
        self.assertEqual(self.journal.state['flatten'], objective)
        self.sdk.assert_called_once()

        self.publish(net=130, orders=(terminal,), trades=(*first, racing))
        self.tick(bid=20000)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertTrue(self.journal.state['cancellations']['entry-order']['resolved'])
        self.assertEqual(self.sdk.call_count, 2)
        flatten = self.journal.state['orders']['BUY:entry:flatten']['request']
        self.assertEqual((flatten['side'], flatten['kind'], flatten['quantity']), ('SELL', 'LIMIT', 130))
        self.assertNotIn('BUY:entry:initial-bsl', self.journal.state['orders'])

    def test_missing_metrics_leave_partial_buy_working_only_until_original_deadline(self):
        self.permission = None
        _, _, _, deadline = self.start_buy()
        self.tick(bid=20025)
        self.assertIsNone(self.permission_checks[-1].allowed)
        self.cancel.assert_not_called()
        self.trader._process_clock_event(deadline - timedelta(milliseconds=1))
        self.cancel.assert_not_called()
        self.trader._process_clock_event(deadline)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertEqual(self.journal.state['flatten']['reason'], 'Working BUY window elapsed')
        self.sdk.assert_called_once()

    def test_bsl_breach_withdraws_partial_buy_even_with_permission(self):
        row, fills, _, _ = self.start_buy()
        self.tick(bid=18800)
        self.assertIs(self.permission_checks[-1].allowed, True)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.sdk.assert_called_once()

        self.publish(net=65, orders=(row | {'status': 'cancelled'},), trades=fills)
        self.tick(bid=19995)
        flatten = self.journal.state['orders']['BUY:entry:flatten']['request']
        self.assertEqual((flatten['quantity'], flatten['reason']), (65, BSL_EXIT))

    def test_zero_fill_permission_block_withdraws_and_settles_flat(self):
        row, _, _, _ = self.start_buy(partial=False)
        self.permission = False
        self.tick()
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.publish(net=0, orders=(row | {'status': 'cancelled'},), trades=())
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertEqual(self.trader.strategy.daily_stats['trades_today'], 0)
        saved = self.journal.state['orders']['BUY:entry']['completed_at']
        self.assertEqual(datetime.fromisoformat(saved), self.at)
        self.sdk.assert_called_once()

    def test_recovered_working_buy_with_missing_context_is_withdrawn(self):
        row, fills, _, _ = self.start_buy()
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.publish(net=65, orders=(row,), trades=fills)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertEqual(self.journal.state['flatten']['reason'], 'Working BUY permission context unavailable')
        self.sdk.assert_called_once()


class LiveEngineBuyWithdrawalTests(LiveEngineBuyBslFixture, unittest.TestCase):
    buy_working_seconds = 6

    def start_working_buy(self):
        self.sdk.side_effect = self.respond
        self.buy()
        deadline = self.at + timedelta(seconds=self.buy_working_seconds)
        row = self.entry_row(0, 'open')
        self.publish(net=0, orders=(row,), trades=())
        return row, deadline

    def test_clock_withdraws_once_at_deadline_without_market_ticks(self):
        row, deadline = self.start_working_buy()
        tick_count = self.trader._engine_tick_count
        reads = self.read.call_count

        def cancel(order_id, variety):
            saved = json.loads(self.journal.path.read_text())['cancellations'][order_id]
            self.assertEqual(datetime.fromisoformat(saved['buy_deadline']), deadline)
            self.assertEqual(saved['outcome'], 'UNKNOWN')
            self.assertFalse(saved['resolved'])
            return {'status': True, 'data': {'orderid': order_id}}

        self.cancel.side_effect = cancel
        self.at = deadline - timedelta(milliseconds=1)
        self.trader._process_clock_event(self.at)
        self.cancel.assert_not_called()

        self.at = deadline
        with self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs:
            self.trader._process_clock_event(self.at)
            self.trader._process_clock_event(self.at)
            self.cancel.assert_called_once_with('entry-order', 'NORMAL')
            saved = self.journal.state['cancellations']['entry-order']
            self.assertFalse(saved['resolved'])
            self.assertEqual(self.trader._engine_tick_count, tick_count)
            self.assertEqual(self.read.call_count, reads)
            self.publish(net=0, orders=(row | {'status': 'cancelled'},), trades=())

        self.assertIn('event=cancel_dispatch reason=working_window_elapsed', '\n'.join(logs.output))
        self.assertIn('status=CANCELLED filled=0', '\n'.join(logs.output))
        state = self.journal.state
        self.assertTrue(state['cancellations']['entry-order']['resolved'])
        self.assertEqual(state['orders']['BUY:entry']['phase'], 'TERMINAL')
        self.assertEqual(state['entry_claim'], 'BUY:entry')
        self.assertIs(self.protection.state, BslState.FLAT)
        self.buy('after-cancel')
        self.sdk.assert_called_once()

    def test_stale_broker_view_waits_for_a_current_snapshot(self):
        row, deadline = self.start_working_buy()
        age = self.trader.config['feed_health']['max_reconciliation_staleness_sec']
        self.at += timedelta(seconds=age + 1)
        self.assertGreater(self.at, deadline)
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.trader._process_clock_event(self.at)
        self.cancel.assert_not_called()
        self.assertEqual(self.journal.state['entry_claim'], 'BUY:entry')

        self.publish(net=0, orders=(row,), trades=())
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')

    def test_lost_buy_and_cancel_acknowledgements_recover_without_resending(self):
        self.sdk.side_effect = TimeoutError
        self.cancel.side_effect = TimeoutError
        self.buy()
        deadline = self.at + timedelta(seconds=self.buy_working_seconds)
        row = self.entry_row(0, 'open')
        self.at = deadline
        self.trader._process_clock_event(self.at)
        self.publish(net=0, orders=(row | {'ordertag': 'unrelated'},), trades=())
        self.cancel.assert_not_called()

        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.publish(net=0, orders=(row,), trades=())
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        saved = self.journal.state['cancellations']['entry-order']
        self.assertEqual(datetime.fromisoformat(saved['buy_deadline']), deadline)
        self.assertEqual(saved['outcome'], 'UNKNOWN')

        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        self.publish(net=0, orders=(row,), trades=())
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertFalse(self.journal.state['cancellations']['entry-order']['resolved'])
        with self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs:
            self.publish(net=0, orders=(row | {'status': 'cancelled'},), trades=())
        self.assertIn('status=CANCELLED filled=0', '\n'.join(logs.output))
        self.assertTrue(self.journal.state['cancellations']['entry-order']['resolved'])
        self.sdk.assert_called_once()

    def check_fill_during_withdrawal(self, quantity, status):
        _, deadline = self.start_working_buy()
        self.at = deadline
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        terminal = self.entry_row(quantity, status)
        fill = self.fill('entry-order', 'racing-fill', 'BUY', quantity, self.at + timedelta(seconds=1))

        self.publish(net=quantity, orders=(terminal,), trades=())
        self.assertFalse(self.journal.state['cancellations']['entry-order']['resolved'])
        self.sdk.assert_called_once()
        with self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs:
            self.publish(net=quantity, orders=(terminal,), trades=(fill,))
        self.assertIn(f'status={status.upper()} filled={quantity}', '\n'.join(logs.output))
        self.assertTrue(self.journal.state['cancellations']['entry-order']['resolved'])
        self.sdk.assert_called_once()  # The post-fill bid has yet to arrive.

        self.tick()
        self.assertEqual(self.sdk.call_count, 2)
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['transactiontype'], order['variety'], order['quantity']),
                         ('SELL', 'STOPLOSS', str(quantity)))
        self.publish(net=quantity, orders=(terminal, self.stop_row(quantity)), trades=(fill,))
        self.assertIs(self.protection.state, BslState.ARMED)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')

    def test_partial_fill_during_withdrawal_arms_for_65(self):
        self.check_fill_during_withdrawal(65, 'cancelled')

    def test_full_fill_during_withdrawal_arms_for_130(self):
        self.check_fill_during_withdrawal(130, 'complete')
