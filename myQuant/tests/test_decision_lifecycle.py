"""Current-engine acceptance cases for the structural execution refactor.

Use the real trader tick path and paper position manager, with an explicit
strategy signal and feed snapshot. These are sequencing/ownership tests, not
profitability tests or a model of real-market execution.
"""
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.events import EntryContext, EntryDecision, TradingSignal
from myQuant.core.metric_failure_exit import trigger as metric_exit_trigger
from myQuant.core.position_manager import PositionManager
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.execution_contract import OrderStatus, Side
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import (
    RunProfile, create_config_from_defaults, validate_and_freeze_config,
)


START = datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc)


class DecisionLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        configure_market_timezone('Asia/Kolkata')
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['risk']['first_trade_lots'] = 4
        self.config = validate_and_freeze_config(config)
        self.manager = PositionManager(self.config, DummyCapital(self.config))
        self.events = []
        self.signal = None
        self.at = START + timedelta(seconds=1)
        self.tick = SimpleNamespace(
            exchange_ts=self.at, ingest_ts=self.at, timestamp_valid=True,
            price_valid=True, price=201.0, connection_generation=1,
        )
        self.tick.to_strategy_mapping = lambda: {'close': self.tick.price}
        self.health = SimpleNamespace(
            price_exit_allowed=True, entry_allowed=True, entry_streak_ready=True,
            snapshot_sequence=1, connection_generation=1, entry_reason='',
        )
        trader = LiveTrader.__new__(LiveTrader)
        trader.config = self.config
        trader._engine_thread_id = threading.get_ident()
        trader.position_manager = self.manager
        trader.executor = PaperExecutor(self.config)
        trader._flatten_reason = None
        trader._flatten_cancel_attempted = set()
        trader.completion_blockers = ()
        trader._last_runtime_now = None
        trader.active_position_id = None
        trader._run_start_time = START
        trader._last_classified_tick = None
        trader._shutdown_requested = False
        trader._shutdown_reason = ''
        trader._shutdown_detail = ''
        trader._shutdown_trigger_time = None
        trader._stop_after_flatten = False
        trader._daily_risk_notification_key = None
        trader._recovery_needs_operator = False
        trader.gui_notification_callback = None
        trader.performance_callback = None
        trader.result_box = None
        trader.last_price = None
        trader.is_running = True
        trader.tick_classifier = SimpleNamespace(classify=lambda *a, **kw: self.tick)
        trader.feed_health_monitor = SimpleNamespace(
            connection_generation=1, record_tick=lambda *a: self.health,
            record_strategy_readiness=lambda **kw: self.health,
            get_snapshot=lambda: self.health,
        )
        trader.strategy = SimpleNamespace(
            cancel_pending_entry=Mock(),
            observe_classified_tick=lambda *a: None,
            get_entry_readiness=lambda: (True, ()),
            evaluate_tick=self.evaluate,
            on_position_closed=lambda *a: self.events.append('finalized'),
            get_effective_session_times=lambda: (time(9, 20), time(15, 10)),
            should_exit_for_session=lambda at: (at.time() >= time(15, 10), 'Session end buffer reached'),
        )
        self.manager.strategy_callback = self.on_fill
        self.trader = trader

    def evaluate(self, *args, **kwargs) -> TradingSignal:
        self.events.append('evaluated')
        return self.signal

    def on_fill(self, info: dict) -> None:
        self.events.append(info['exit_reason'])

    def open(self, lots: int = 2, at: datetime = START) -> str:
        position_id = self.manager.open_position('NIFTY', 200.0, at, at, lots_override=lots)
        self.assertIsNotNone(position_id)
        self.trader.active_position_id = position_id
        return position_id

    def process(self, price: float, action: str = None, reason: str = 'Metric Exit') -> None:
        self.tick.price = price
        self.signal = None if action is None else TradingSignal(
            action=action, timestamp=self.tick.exchange_ts, price=price, reason=reason)
        self.trader._process_raw_tick(
            {'exchange_timestamp': self.tick.exchange_ts, 'connection_generation': 1},
            'NIFTY', observed_at=None)

    def exits(self) -> list:
        return [(trade.exit_reason, trade.quantity) for trade in self.manager.completed_trades]

    def test_tp1_precedes_existing_strategy_close_of_remainder(self) -> None:
        self.open()
        self.process(202.0, 'CLOSE', 'Momentum Exit')
        self.assertEqual(self.exits(), [('Take Profit 1', 65), ('Momentum Exit', 65)])
        self.assertEqual(self.events, ['evaluated', 'Take Profit 1', 'Momentum Exit', 'finalized'])
        self.assertIsNone(self.trader.active_position_id)
        self.assertFalse(self.manager.positions)

    def test_full_tp1_consumes_strategy_close_without_a_second_fill(self) -> None:
        self.open(1)
        self.process(202.0, 'CLOSE')
        self.assertEqual(self.exits(), [('Take Profit 1', 65)])
        self.assertEqual(self.events, ['evaluated', 'Take Profit 1', 'finalized'])

    def test_partial_strategy_close_uses_the_remainder_after_tp1(self) -> None:
        pid = self.open(4)
        self.process(202.0, 'CLOSE_PARTIAL', 'Strategy reduction')
        self.assertEqual(self.exits(), [('Take Profit 1', 130), ('Strategy reduction', 65)])
        self.assertEqual(self.manager.positions[pid].current_quantity, 65)
        self.assertEqual(self.trader.active_position_id, pid)
        self.assertNotIn('finalized', self.events)

    def test_bsl_consumes_strategy_close_without_a_second_fill(self) -> None:
        self.open()
        self.process(187.0, 'CLOSE')
        self.assertEqual(len(self.exits()), 1)
        self.assertEqual(self.exits()[0][1], 130)
        self.assertNotEqual(self.exits()[0][0], 'Metric Exit')
        self.assertIsNone(self.trader.active_position_id)

    def test_bsl_precedes_an_also_crossed_trailing_stop(self) -> None:
        pid = self.open()
        position = self.manager.positions[pid]
        position.trailing_activated = True
        position.trailing_stop_price = 195.0
        self.process(187.0)
        self.assertEqual(len(self.exits()), 1)
        self.assertEqual(self.exits()[0][0], 'Base SL')

    def test_already_armed_calendar_exit_precedes_bsl(self) -> None:
        self.open()
        self.manager.arm_pending_exit_all('Time Limit')
        self.process(187.0, 'CLOSE')
        self.assertEqual(self.exits(), [('Time Limit', 130)])

    def test_jump_through_targets_keeps_both_legs_and_consumes_strategy_close(self) -> None:
        self.open(3)
        self.process(205.0, 'CLOSE')
        self.assertEqual(self.exits(), [('Take Profit 1', 65), ('Take Profit 2', 130)])
        self.assertFalse(self.manager.positions)
        self.assertIsNone(self.trader.active_position_id)

    def test_cts_fallback_does_not_override_a_target_on_the_same_price_check(self) -> None:
        pid = self.open()
        position = self.manager.positions[pid]
        position.cascading_cts_enabled = True
        position.cts_leg_expiry_time = self.at
        self.manager._check_cascading_cts = Mock(return_value={'quantity': 130, 'exit_reason': 'CTS'})
        exits = self.manager.check_exit_conditions(pid, 202.0, self.at, self.at)
        self.assertEqual(exits, [(65, 'Take Profit 1')])
        self.manager._check_cascading_cts.assert_not_called()

    def test_price_exit_is_withheld_but_calendar_exit_still_arms_on_untrusted_feed(self) -> None:
        self.open()
        self.health.price_exit_allowed = False
        self.manager.arm_pending_exit_all('Time Limit')
        self.process(187.0, 'CLOSE')
        self.assertEqual(self.exits(), [])
        self.assertEqual(next(iter(self.manager.positions.values())).pending_calendar_exit, 'Time Limit')
        self.health.price_exit_allowed = True
        self.process(189.0)
        self.assertEqual(self.exits(), [('Time Limit', 130)])

    def test_exact_cutoff_flattens_before_strategy_evaluation(self) -> None:
        self.open()
        self.tick.exchange_ts = START.replace(hour=9, minute=40)
        self.tick.ingest_ts = self.tick.exchange_ts
        self.process(202.0, 'BUY')
        self.assertTrue(self.trader._shutdown_requested)
        self.assertNotIn('evaluated', self.events)
        self.assertEqual(self.exits(), [('Session End', 130)])
        self.assertFalse(self.trader.is_running)

    def test_last_tick_before_cutoff_uses_normal_tp_path(self) -> None:
        self.tick.exchange_ts = START.replace(hour=9, minute=39, second=59)
        self.tick.ingest_ts = self.tick.exchange_ts
        self.open(at=self.tick.exchange_ts - timedelta(seconds=1))
        self.process(202.0)
        self.assertFalse(self.trader._shutdown_requested)
        self.assertEqual(self.exits(), [('Take Profit 1', 65)])

    def test_tp1_ratchet_and_independent_trailing_activation_remain_separate(self) -> None:
        pid = self.open()
        self.process(202.0)
        position = self.manager.positions[pid]
        self.assertTrue(position.tp_executed[0])
        self.assertEqual(position.stop_loss_price, 200.0)
        self.assertFalse(position.trailing_activated)
        self.process(203.0)
        self.assertTrue(position.trailing_activated)
        self.assertEqual(position.trailing_stop_price, 195.0)
        self.assertEqual(position.stop_loss_price, 200.0)

    def test_close_signal_cannot_be_redirected_to_a_different_position(self) -> None:
        pid = self.open()
        signal = TradingSignal(action='CLOSE', price=201.0)
        self.trader._last_classified_tick = self.tick
        self.trader._resolve_tick_actions(signal, self.tick, self.health,
                                          evaluated_position_id='a-different-position')
        self.assertIn(pid, self.manager.positions)
        self.assertEqual(self.exits(), [])

    def test_partial_close_signal_cannot_be_redirected_to_a_different_position(self) -> None:
        pid = self.open()
        self.trader._resolve_tick_actions(TradingSignal(action='CLOSE_PARTIAL'), self.tick, self.health,
                                          evaluated_position_id='a-different-position')
        self.assertEqual(self.manager.positions[pid].current_quantity, 130)
        self.assertEqual(self.exits(), [])

    def test_resolution_rejects_a_non_engine_thread_before_any_fill(self) -> None:
        pid = self.open()
        self.trader._engine_thread_id = -1
        with self.assertRaisesRegex(RuntimeError, 'engine thread'):
            self.trader._resolve_tick_actions(TradingSignal(action='CLOSE'), self.tick, self.health,
                                              evaluated_position_id=pid)
        self.assertEqual(self.exits(), [])


class PaperProviderRoundTripTests(unittest.TestCase):
    def test_pending_entry_tp1_and_tp2_fills_reconcile_through_the_resolver(self) -> None:
        configure_market_timezone('Asia/Kolkata')
        replay_contract = contract()
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['instrument'].update(symbol=replay_contract.symbol, instrument_type='NIFTY')
        config['risk']['first_trade_lots'] = 4
        config['performance']['instrumentation_enabled'] = False
        prices = {21: 201, 22: 199, 24: 202, 25: 202.5, 26: 205, 27: 204.5}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'partials.csv'
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(START + timedelta(seconds=i)).isoformat()},{prices.get(i, 200)},0\n'
                for i in range(28)
            ), encoding='utf-8')
            config['data_source']['filepath'] = str(path)
            frozen = validate_and_freeze_config(config)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            snapshots = {}

            def liquidity(order, price, at):
                step = int((at - START).total_seconds())
                if step == 20:
                    return 0
                if step in (22, 24, 26):
                    return 65
                if step in (25, 27):
                    position = trader.position_manager.positions[trader.active_position_id]
                    snapshots[step] = (position.current_quantity, position.tp_executed.copy(),
                                       position.stop_loss_price, trader.strategy.in_position)
                    if step == 25:
                        self.assertEqual(metric_exit_trigger(
                            [{'exit_rule_id': 'pre', 'trigger': 'NEGATIVE_EMA_PRE_TP1'}],
                            {'metric_exit_rule_ids': ['pre']}, position, {'fast_ema': 1, 'slow_ema': 2},
                            float(price),
                        ), 'pre')
                return order.remaining_quantity

            trader = LiveTrader(frozen, components, paper_round_trip_contract=replay_contract,
                                paper_fill_quantity=liquidity)
            trader.skip_excel_export = True
            manager, provider = trader.position_manager, trader.executor

            def evaluate(tick, *, entry_health, working_entry=None):
                if working_entry is not None:
                    working_entry.allowed = True
                step = int((tick.exchange_ts - START).total_seconds())
                if step in (20, 21):
                    self.assertTrue(entry_health.entry_allowed)
                    self.assertFalse(manager.positions)
                    if step == 21:
                        self.assertEqual(provider.orders()[0].status, OrderStatus.OPEN)
                        self.assertGreater(provider.funds().reserved, 52000)
                    trader.strategy._pending_decision = EntryDecision(
                        True, 4, 12.0, 'STANDARD', 'Replay entry authorized',
                        {'entry_decision_id': f'partials-{step}'},
                    )
                    if step == 20:
                        trader.strategy._stage_entry_analysis(
                            timestamp=tick.exchange_ts, price=tick.price,
                            updated_tick=tick.to_strategy_mapping(),
                            decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=tick.price, reason='Replay entry authorized',
                                         metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                                   'connection_generation': entry_health.connection_generation})
                if step == 22:
                    self.assertFalse(manager.positions)
                if step in (23, 24):
                    position = manager.positions[trader.active_position_id]
                    self.assertEqual(position.current_quantity, 65 if step == 23 else 260)
                    self.assertEqual(position.entry_price, 199 if step == 23 else 199.75)
                    self.assertEqual(trader.strategy.position_entry_price, position.entry_price)
                    self.assertEqual(trader.strategy.daily_stats['trades_today'], 1)
                if step == 25:
                    position = manager.positions[trader.active_position_id]
                    self.assertTrue(position.tp_executed[0])
                    self.assertEqual(position.stop_loss_price, 199.75)
                    return TradingSignal(action='CLOSE', price=tick.price, reason='Stale pre-TP1 exit',
                                         metadata={'pre_tp1_only': True})
                return None

            with self.assertNoLogs('myQuant.live.trader', level='ERROR'), \
                 patch.object(trader, 'enqueue_entry_telemetry', wraps=trader.enqueue_entry_telemetry) as telemetry, \
                 patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch('socket.socket.connect', side_effect=AssertionError('paper is offline')):
                trader.start()

            self.assertEqual(snapshots[25], (195, [False, False], 187.75, True))
            self.assertEqual(trader.entry_telemetry_written, 1)
            self.assertEqual(trader.entry_telemetry_dropped, 0)
            self.assertEqual(telemetry.call_count, 1)
            event = telemetry.call_args.args[0]
            self.assertEqual(event['decision_telemetry']['entry_decision_id'], 'partials-20')
            self.assertEqual(event['execution_telemetry']['executed_qty'], 65)
            self.assertEqual(snapshots[27], (65, [True, False], 199.75, True))
            orders = provider.orders()
            self.assertEqual([(o.request.side, o.request.quantity, o.status) for o in orders],
                             [(Side.BUY, 260, OrderStatus.FILLED),
                              (Side.SELL, 130, OrderStatus.FILLED),
                              (Side.SELL, 130, OrderStatus.CANCELLED),
                              (Side.SELL, 65, OrderStatus.FILLED)])
            self.assertEqual([(t.exit_reason, t.quantity, t.exit_price) for t in manager.completed_trades],
                             [('Take Profit 1', 65, 202), ('Take Profit 1', 65, 202.5),
                              ('Take Profit 2', 65, 205), ('Take Profit 2', 65, 204.5)])
            funds = provider.funds()
            self.assertAlmostEqual(sum(t.commission for t in manager.completed_trades), float(funds.charges_paid))
            self.assertAlmostEqual(sum(t.net_pnl for t in manager.completed_trades), float(funds.cash) - 100000)
            self.assertFalse(trader.strategy.in_position)
            self.assertFalse(manager.positions)
            self.assertEqual((trader.finalization_errors, trader.completion_blockers), ([], ()))

    def test_resolver_posts_full_buy_and_metric_exit_from_simulated_fills(self) -> None:
        self._round_trip(197.0, 'Metric Exit')

    def test_full_base_stop_uses_the_same_provider_exit_route(self) -> None:
        self._round_trip(187.0, 'Base SL')

    def test_base_stop_cancels_the_unfilled_entry_before_selling_the_confirmed_lot(self) -> None:
        self._round_trip(187.0, 'Base SL', partial_entry=True)

    def _round_trip(self, exit_price: float, exit_reason: str, *, partial_entry: bool = False) -> None:
        configure_market_timezone('Asia/Kolkata')
        replay_contract = contract()
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['instrument']['symbol'] = replay_contract.symbol
        config['instrument']['instrument_type'] = 'NIFTY'
        config['risk']['first_trade_lots'] = 2
        config['performance']['instrumentation_enabled'] = False
        buy_time = START + timedelta(seconds=20)
        exit_time = buy_time + timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'round_trip.csv'
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(START + timedelta(seconds=i)).isoformat()},{exit_price if i == 21 else 200},0\n'
                for i in range(22)
            ), encoding='utf-8')
            config['data_source']['filepath'] = str(path)
            frozen = validate_and_freeze_config(config)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            def liquidity(order, price, at):
                if partial_entry and order.request.side == Side.BUY:
                    return 65 if order.filled_quantity == 0 else 0
                return order.remaining_quantity

            trader = LiveTrader(frozen, components, paper_round_trip_contract=replay_contract,
                                paper_fill_quantity=liquidity)
            trader.skip_excel_export = True
            manager, provider = trader.position_manager, trader.executor
            original_fill = provider.fill
            seen = []

            expected_qty = 65 if partial_entry else 130

            def fill(order_id, price, at, *, quantity=None):
                order = provider.get_order(order_id)
                self.assertEqual(order.status, OrderStatus.OPEN)
                if order.request.side == Side.BUY:
                    self.assertFalse(manager.positions)
                    self.assertFalse(trader.strategy.in_position)
                    self.assertGreater(provider.funds().reserved, 26000)
                else:
                    self.assertEqual(manager.positions[trader.active_position_id].current_quantity, expected_qty)
                    self.assertFalse(manager.completed_trades)
                seen.append(order.request.side)
                return original_fill(order_id, price, at, quantity=quantity)

            def evaluate(tick, *, entry_health, working_entry=None):
                if working_entry is not None:
                    working_entry.allowed = True
                if tick.exchange_ts == buy_time:
                    self.assertTrue(entry_health.entry_allowed)
                    trader.strategy._pending_decision = EntryDecision(
                        True, 4, 12.0, 'STANDARD', 'Replay entry authorized',
                        {'entry_decision_id': 'round-trip-entry'},
                    )
                    trader.strategy._stage_entry_analysis(
                        timestamp=tick.exchange_ts, price=tick.price,
                        updated_tick=tick.to_strategy_mapping(),
                        decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=199.0, reason='Replay entry authorized',
                                         metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                                   'connection_generation': entry_health.connection_generation})
                if tick.exchange_ts == exit_time:
                    position = manager.positions[trader.active_position_id]
                    self.assertTrue(position.execution_managed)
                    self.assertEqual(position.entry_price, 200.0)
                    self.assertEqual(position.stop_loss_price, 188.0)
                    self.assertEqual(position.current_quantity, expected_qty)
                    self.assertFalse(position.accounting_pending)
                    self.assertTrue(trader.strategy.in_position)
                    self.assertAlmostEqual(manager.get_portfolio_value(200), 100000 - position.entry_cost_total)
                    if exit_reason == 'Metric Exit':
                        return TradingSignal(action='CLOSE', price=exit_price, reason=exit_reason)
                return None

            with self.assertNoLogs('myQuant.live.trader', level='ERROR'), \
                 patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(provider, 'fill', side_effect=fill), \
                 patch.object(manager, 'open_position', side_effect=AssertionError('legacy buy')), \
                 patch.object(manager, 'close_position_partial', side_effect=AssertionError('legacy sell')), \
                 patch('socket.socket.connect', side_effect=AssertionError('paper is offline')):
                trader.start()

            self.assertEqual(seen, [Side.BUY, Side.SELL])
            self.assertEqual(trader.entry_telemetry_written, 1)
            self.assertEqual(trader.entry_telemetry_dropped, 0)
            self.assertEqual(len(manager.completed_trades), 1)
            trade = manager.completed_trades[0]
            self.assertEqual((trade.entry_time, trade.exit_time, trade.quantity), (buy_time, exit_time, expected_qty))
            self.assertEqual((trade.entry_price, trade.exit_price, trade.exit_reason), (200.0, exit_price, exit_reason))
            self.assertEqual(trade.gross_pnl, (exit_price - 200) * expected_qty)
            if partial_entry:
                self.assertEqual(provider.orders()[0].status, OrderStatus.CANCELLED)
                self.assertEqual(provider.orders()[0].released_quantity, 65)
            funds = provider.account(exit_time).funds
            self.assertAlmostEqual(trade.commission, float(funds.charges_paid))
            self.assertAlmostEqual(trade.net_pnl, float(funds.cash) - 100000)
            self.assertAlmostEqual(manager.daily_realized_pnl(exit_time), trade.net_pnl)
            self.assertAlmostEqual(manager.daily_risk_status['assessed_pnl'], trade.net_pnl)
            self.assertAlmostEqual(manager.get_performance_summary()['total_pnl'], trade.net_pnl)
            self.assertFalse(manager.positions)
            self.assertIsNone(trader.active_position_id)
            self.assertFalse(trader.strategy.in_position)
            self.assertEqual((trader.finalization_errors, trader.completion_blockers), ([], ()))
            execution = provider.fills()[-1]
            order = provider.apply_execution(execution, observed_at=exit_time)
            self.assertFalse(manager.apply_confirmed_execution(order, execution))
            self.assertEqual(provider.account(exit_time).funds, funds)
            self.assertEqual(manager.completed_trades, [trade])


class DynamicRuleBoundaryTests(unittest.TestCase):
    def test_current_enabled_general_avoid_blocks_no_positive_match(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        engine = self.engine(config)
        decision = engine.evaluate_entry(base_lots=2)
        self.assertIsNone(decision.telemetry['matched_entry_rule_id'])
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.lots, 0)
        self.assertEqual(decision.reason, 'AVOID_RULE_BLOCK:AVOID_BLOCK_BASELINE_UNCLASSIFIED')

    def test_explicitly_disabled_avoid_family_is_respected(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['file_apple_protection'] = False
        config['empirical_entry_permission']['avoid_rules_enabled'] = False
        engine = self.engine(config)
        decision = engine.evaluate_entry(base_lots=2)
        self.assertIsNone(decision.telemetry['matched_entry_rule_id'])
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.lots, 2)
        self.assertEqual(decision.telemetry['avoid_action'], 'DISABLED')

    @staticmethod
    def engine(config: dict) -> EmpiricalEntryPermission:
        configure_market_timezone('Asia/Kolkata')
        engine = EmpiricalEntryPermission(validate_and_freeze_config(config))
        engine.update_runtime_context(EntryContext(timestamp=START, current_price=200.0))
        engine.update_market_features(entry_atr_slope=999999.0, entry_ema_gap_signed=999999.0, side='CE')
        return engine


if __name__ == '__main__':
    unittest.main()
