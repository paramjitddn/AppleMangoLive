"""Option C: real resolver/PM/provider transitions; no broker connection."""
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.core.metric_failure_exit import trigger
from myQuant.live.execution_contract import Side
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests import test_decision_lifecycle as lifecycle
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class TP1CompletionTests(unittest.TestCase):
    def run_round_trip(self, *, lots=4, ratchet=True):
        start = lifecycle.START
        cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
        cfg['risk']['first_trade_lots'] = lots
        cfg['risk']['asl_ratchet_enabled'] = ratchet
        cfg['performance']['instrumentation_enabled'] = False
        prices = {21: 202, 22: 202, 23: 203, 24: 202.5, 25: 203.5, 26: 205}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'tp1.csv'
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(start + timedelta(seconds=i)).isoformat()},{prices.get(i, 200)},0\n'
                for i in range(27)), encoding='utf-8')
            cfg['data_source']['filepath'] = str(path)
            frozen = validate_and_freeze_config(cfg)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            snapshots = {}

            def liquidity(order, price, at):
                step = int((at - start).total_seconds())
                if order.request.reason == 'Take Profit 1':
                    if step in (21, 23):
                        return 0
                    if step == 22:
                        return min(65, order.remaining_quantity)
                return order.remaining_quantity

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity)
            trader.skip_excel_export = True
            manager, provider = trader.position_manager, trader.executor
            metric_state = {'metric_exit_rule_ids': ['pre']}

            def evaluate(tick, *, entry_health):
                if tick.exchange_ts == start + timedelta(seconds=20):
                    trader.strategy._pending_decision = EntryDecision(
                        True, lots, 12.0, 'STANDARD', 'Option C test',
                        {'entry_decision_id': 'tp1-option-c'})
                    trader.strategy._stage_entry_analysis(
                        timestamp=tick.exchange_ts, price=tick.price,
                        updated_tick=tick.to_strategy_mapping(), decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=tick.price, reason='Option C test',
                        metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                  'connection_generation': entry_health.connection_generation})
                return None

            original = trader._process_engine_event
            def process(event):
                original(event)
                if not isinstance(event, RawTickEngineEvent):
                    return
                step = int((event.raw_tick['exchange_timestamp'] - start).total_seconds())
                if step < 20:
                    return
                position = manager.positions.get(trader.active_position_id)
                if position is None:
                    snapshots[step] = None
                    return
                eligible = trigger([{'exit_rule_id': 'pre', 'trigger': 'NEGATIVE_EMA_PRE_TP1'}],
                    metric_state, position, {'fast_ema': 1, 'slow_ema': 2}, prices.get(step, 200))
                snapshots[step] = {
                    'quantity': position.current_quantity, 'tp1': position.tp_executed[0],
                    'stop': position.stop_loss_price, 'cts_leg': position.cts_current_leg_index,
                    'cts_start': position.cts_leg_start_time,
                    'trailing': position.trailing_activated, 'trail': position.trailing_stop_price,
                    'metric_eligible': eligible == 'pre',
                }

            with patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(trader, '_process_engine_event', side_effect=process), \
                 patch('socket.socket.connect', side_effect=AssertionError('Option C paper test must stay offline')):
                trader.start()
            self.assertEqual(trader.finalization_errors, [])
            self.assertEqual(trader.completion_blockers, ())
            self.assertFalse(manager.positions)
            self.assertTrue(all(not o.working for o in provider.orders()))
            return trader, snapshots

    def test_full_allocation_drives_metric_ratchet_and_cts_transition(self):
        trader, states = self.run_round_trip()
        for step, quantity in ((21, 260), (22, 195), (23, 195)):
            self.assertEqual(states[step]['quantity'], quantity)
            self.assertFalse(states[step]['tp1'])
            self.assertTrue(states[step]['metric_eligible'])
            self.assertEqual(states[step]['stop'], 188)
            self.assertEqual(states[step]['cts_leg'], 0)
            self.assertEqual(states[step]['cts_start'], lifecycle.START + timedelta(seconds=20))
        # Ordinary trailing activation remains independent of TP1 execution.
        self.assertTrue(states[23]['trailing'])
        self.assertEqual(states[23]['trail'], 195)
        self.assertEqual(states[24]['quantity'], 130)
        self.assertTrue(states[24]['tp1'])
        self.assertFalse(states[24]['metric_eligible'])
        self.assertEqual(states[24]['stop'], 200)
        self.assertEqual(states[24]['cts_leg'], 1)
        self.assertEqual(states[24]['cts_start'], lifecycle.START + timedelta(seconds=24))
        self.assertFalse(states[25]['metric_eligible'])
        self.assertIsNone(states[26])
        self.assertEqual([(t.exit_reason, t.quantity) for t in trader.position_manager.completed_trades],
                         [('Take Profit 1', 65), ('Take Profit 1', 65), ('Take Profit 2', 130)])

    def test_one_lot_finishes_at_tp1_without_remainder_or_extra_sell(self):
        trader, states = self.run_round_trip(lots=1)
        self.assertTrue(states[21]['metric_eligible'])
        self.assertIsNone(states[22])
        self.assertEqual([(t.exit_reason, t.quantity) for t in trader.position_manager.completed_trades],
                         [('Take Profit 1', 65)])

    def test_disabled_ratchet_is_respected_after_tp1_completion(self):
        trader, states = self.run_round_trip(ratchet=False)
        self.assertTrue(states[24]['tp1'])
        self.assertFalse(states[24]['metric_eligible'])
        self.assertEqual(states[24]['stop'], 188)
        self.assertTrue(states[24]['trailing'])

    def test_same_tick_tp1_completion_invalidates_only_pre_tp1_signals(self):
        for action in ('CLOSE', 'CLOSE_PARTIAL'):
            with self.subTest(action=action):
                case = lifecycle.DecisionLifecycleTests()
                case.setUp()
                pid = case.open(4)
                case.tick.price = 202
                case.signal = TradingSignal(action=action, price=202, reason='Metric Exit: pre',
                                            metadata={'pre_tp1_only': True})
                case.trader._process_raw_tick(
                    {'exchange_timestamp': case.tick.exchange_ts, 'connection_generation': 1},
                    'NIFTY', observed_at=None)
                self.assertEqual(case.exits(), [('Take Profit 1', 130)])
                self.assertEqual(case.manager.positions[pid].current_quantity, 130)


if __name__ == '__main__':
    unittest.main()
