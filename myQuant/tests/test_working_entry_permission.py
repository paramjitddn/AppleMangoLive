"""Working BUY permission through the FILE_PAPER resolver and real CSV rules."""
from datetime import timedelta
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from myQuant.core.events import TradingSignal
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests.test_decision_lifecycle import START
from myQuant.tests.test_entry_rule_evidence import AVOID_FIELDS, ENTRY_FIELDS, _write_csv
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class WorkingEntryPermissionTests(unittest.TestCase):
    def run_case(self, scenario, *, blocked_writer=False, failed_writer=False):
        race = scenario == 'race'
        lost_response = scenario == 'lost-response'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prices = {21: 199.95 if race else 200.10, 22: 199.90, 23: 199.90}
            ticks = root / 'ticks.csv'
            ticks.write_text('timestamp,price,volume\n' + ''.join(
                f'{(START + timedelta(seconds=i)).isoformat()},{prices.get(i, 200)},0\n'
                for i in range(31)), encoding='utf-8')
            entries, avoids = root / 'EntryRules.csv', root / 'AvoidRules.csv'
            _write_csv(entries, ENTRY_FIELDS, [{
                'enabled': 'TRUE', 'priority': 1, 'rule_id': 'ALLOW', 'lot_multiplier': 1,
                'expiry_mode': 'ANY', 'allow_first_entry': 'TRUE', 'seconds_since_last_entry_min': 60,
            }])
            _write_csv(avoids, AVOID_FIELDS, [{
                'enabled': 'TRUE', 'priority': 1, 'avoid_rule_id': 'AVOID_CHANGED_METRIC',
                'action': 'BLOCK', 'reason': 'Changed metric', 'applies_to_entry_rule': '*',
                'side': '*', 'entry_ema_gap_signed_min': 2, 'unresolved_policy': 'WARN_ONLY',
            }])
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
            cfg['file_apple_protection'] = False  # Synthetic CSVs have no Apple rows.
            cfg['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
            cfg['data_source']['filepath'] = str(ticks)
            cfg['risk']['first_trade_lots'] = 3 if race else 2
            cfg['risk']['max_positions_per_day'] = 1
            cfg['performance']['instrumentation_enabled'] = False
            cfg['empirical_entry_permission'].update(
                enabled=True, entry_rules_mode='ALLOW_LIST', rules_csv_path=str(entries),
                first_entry_max_lots=3 if race else 2,
                avoid_rules_enabled=True, avoid_rules_csv_path=str(avoids),
            )
            frozen = validate_and_freeze_config(cfg)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            components.source.file_simulator.tick_delay = 0
            journal = IntentJournal(root / 'journal', account_id='PAPER', run_profile='FILE_PAPER',
                                    authorization_id='working-entry') if race else None
            snapshots, checks, fill_attempts = {}, {}, []
            step = 0

            def liquidity(order, price, at):
                if order.request.side == Side.SELL:
                    return order.remaining_quantity
                fill_attempts.append(step)
                if step == 20 or (race and step == 22):
                    return 0
                return 65 if race and step == 21 else order.remaining_quantity

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity, intent_journal=journal)
            trader.skip_excel_export = True
            writer_started = Event()
            release_writer = Event()
            marker = object()
            original_writer = trader._write_permission_diagnostic

            def write_permission(item):
                if item is marker:
                    writer_started.set()
                    if failed_writer:
                        raise OSError("simulated diagnostic sink failure")
                    if not release_writer.wait(5):
                        raise TimeoutError("test writer was not released")
                    return
                original_writer(item)

            # Start the deliberately stalled writer before BUY dispatch. Use a
            # one-slot queue so the veto and racing-fill paths see saturation.
            if blocked_writer or failed_writer:
                self.addCleanup(release_writer.set)
                if blocked_writer:
                    trader.entry_telemetry_queue.maxsize = 1
                patched_writer = patch.object(trader, "_write_permission_diagnostic", side_effect=write_permission)
                patched_writer.start()
                self.addCleanup(patched_writer.stop)
                # Permission work normally carries a tick ID at index 1.
                marker = (marker, 0)
                trader._queue_entry_telemetry("permission", marker)
                self.assertTrue(writer_started.wait(3))
            strategy, provider = trader.strategy, trader.executor
            process_event, confirm_cancel = trader._process_engine_event, provider.confirm_cancel
            submit_order, evaluate_tick = provider.submit, strategy.evaluate_tick

            def features(**kwargs):
                if scenario == 'valid' and step == 22:
                    return None
                veto = (scenario in ('veto', 'lost-response') and step == 22) or (race and step == 23)
                return {'entry_atr_slope': 0.1, 'entry_ema_gap_signed': 3 if veto else 1,
                        'entry_atr': 1, 'green_ticks': 3}

            def evaluate(tick, *, entry_health, working_entry=None):
                if step == 27 and trader.active_position_id:
                    return TradingSignal(action='CLOSE', price=tick.price, reason='Test exit')
                if step != 20 and working_entry is None:
                    return None
                strategy.session_warmup_complete = strategy.warmup_complete = True
                signal = evaluate_tick(tick, entry_health=entry_health, working_entry=working_entry)
                if working_entry is not None:
                    checks[step] = (working_entry.allowed, working_entry.reason)
                return signal

            def submit(request):
                order = submit_order(request)
                if lost_response and request.side == Side.BUY:
                    raise TimeoutError("BUY response lost after acceptance")
                return order

            def process(event):
                nonlocal step
                if not isinstance(event, RawTickEngineEvent):
                    return process_event(event)
                at = event.raw_tick['exchange_timestamp']
                step = int((at - START).total_seconds())
                if lost_response and step == 24:
                    order = provider.orders()[0]
                    trader.notify_paper_entry_observation(order.request.intent_id, order)
                if race and step in (24, 25):
                    order = provider.orders()[0]
                    if step == 24:
                        self.assertTrue(order.cancel_requested)
                        fill = Fill('racing-buy', order.order_id, 'PAPER', order.request.contract,
                                    Side.BUY, 65, 199.90, at)
                        provider.apply_execution(fill, observed_at=at)
                    else:
                        confirm_cancel(order.order_id, at, filled_quantity=130)
                process_event(event)
                if step >= 20:
                    order = provider.orders()[0]
                    position = trader.position_manager.positions.get(trader.active_position_id)
                    snapshots[step] = (order, 0 if position is None else position.current_quantity,
                                       trader._paper_working is not None)
                if blocked_writer and step == 28:
                    self.assertTrue(writer_started.is_set())
                    self.assertFalse(release_writer.is_set())
                    self.assertGreater(trader._entry_diagnostic_dropped, 0)
                    with self.assertLogs("myQuant.live.trader", level="WARNING") as captured:
                        trader.flush_entry_telemetry(timeout_seconds=0)
                    self.assertTrue(trader._entry_telemetry_thread.is_alive())
                    self.assertTrue(any("complete=False" in line and "worker_active=True" in line
                                        for line in captured.output))
                    release_writer.set()
                    trader._entry_telemetry_thread.join(3)
                    self.assertFalse(trader._entry_telemetry_thread.is_alive())

            with patch.object(strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(strategy, '_check_and_start_session', return_value=False), \
                 patch.object(strategy, 'process_tick_or_bar',
                              side_effect=lambda tick: {**tick, 'atr': 1, 'fast_ema': 201, 'slow_ema': 200}), \
                 patch.object(strategy, '_check_consecutive_green_ticks', return_value=True), \
                 patch.object(strategy.signal_generator, 'evaluate_entry', return_value=True), \
                 patch.object(strategy.signal_generator, 'check_momentum_decay', return_value=True), \
                 patch.object(strategy, 'check_advanced_direction_filter_dynamic', return_value=True), \
                 patch.object(strategy, '_refresh_canonical_entry_feature_snapshot', side_effect=features), \
                 patch.object(strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(trader, '_process_engine_event', side_effect=process), \
                 patch.object(provider, 'confirm_cancel',
                              side_effect=(lambda order_id, at, **kw: provider.get_order(order_id))
                              if race else confirm_cancel) as confirmation, \
                 patch.object(provider, 'submit', side_effect=submit), \
                 patch.object(provider, 'cancel', wraps=provider.cancel) as cancellation, \
                 patch('socket.socket.connect', side_effect=AssertionError('Paper test must stay offline')):
                trader.start()
                self.assertEqual(cancellation.call_count, int(scenario != 'valid'))
                self.assertEqual(confirmation.call_count, int(scenario != 'valid'))
            self.assertEqual(trader.finalization_errors, [])
            self.assertEqual(trader.completion_blockers, ())
            self.assertEqual(len([o for o in provider.orders() if o.request.side == Side.BUY]), 1)
            self.assertFalse(trader.position_manager.positions)
            if failed_writer:
                self.assertEqual(trader._entry_diagnostic_failed, 1)
                self.assertGreater(trader._entry_diagnostic_written, 0)
            return snapshots, checks, fill_attempts, provider.fills()

    def test_working_buy_keeps_limit_and_waits_for_current_evidence(self):
        snapshots, checks, attempts, fills = self.run_case('valid')
        original = snapshots[20][0]
        self.assertTrue(checks[21][0])
        self.assertEqual(snapshots[21][0].status, OrderStatus.OPEN)
        self.assertIsNone(checks[22][0])
        self.assertEqual(snapshots[22][1], 0)
        self.assertTrue(checks[23][0])
        self.assertEqual(snapshots[23][0].order_id, original.order_id)
        self.assertEqual(snapshots[23][0].request, original.request)
        self.assertEqual(snapshots[23][1], 130)
        self.assertEqual(attempts, [20, 23])
        self.assertEqual([f.quantity for f in fills if f.side == Side.BUY], [130])

    def test_avoid_rule_cancels_on_the_first_fillable_tick(self):
        snapshots, checks, attempts, fills = self.run_case('veto')
        self.assertFalse(checks[22][0])
        self.assertIn('AVOID_CHANGED_METRIC', checks[22][1])
        self.assertEqual(snapshots[22][0].status, OrderStatus.CANCELLED)
        self.assertEqual(snapshots[22][1:], (0, False))
        self.assertEqual(attempts, [20])
        self.assertEqual(fills, ())

        snapshots, checks, attempts, fills = self.run_case('lost-response')
        self.assertFalse(checks[22][0])
        self.assertEqual(snapshots[23][0].status, OrderStatus.OPEN)
        self.assertEqual(snapshots[23][1:], (0, True))
        self.assertEqual(snapshots[25][0].status, OrderStatus.CANCELLED)
        self.assertEqual(snapshots[25][1:], (0, False))
        self.assertEqual(attempts, [])
        self.assertEqual(fills, ())

    def test_full_diagnostic_queue_keeps_cancellation_and_racing_fill_workflow_identical(self):
        baseline, decisions, attempts, fills = self.run_case("race")
        stalled, stalled_decisions, stalled_attempts, stalled_fills = self.run_case("race", blocked_writer=True)
        self.assertEqual(decisions, stalled_decisions)
        self.assertEqual(attempts, stalled_attempts)
        self.assertEqual([(f.side, f.quantity, f.price) for f in fills],
                         [(f.side, f.quantity, f.price) for f in stalled_fills])
        for step in baseline:
            order, quantity, slot = baseline[step]
            actual, actual_quantity, actual_slot = stalled[step]
            self.assertEqual((order.status, order.filled_quantity, quantity, slot),
                             (actual.status, actual.filled_quantity, actual_quantity, actual_slot))

    def test_failed_writer_keeps_the_130_unit_buy_and_sell(self):
        snapshots, _, _, fills = self.run_case("valid", failed_writer=True)
        self.assertEqual(snapshots[23][1], 130)
        self.assertEqual([(f.side, f.quantity) for f in fills], [(Side.BUY, 130), (Side.SELL, 130)])

    def test_partial_buy_and_racing_fill_are_managed_until_cancellation_settles(self):
        snapshots, checks, attempts, fills = self.run_case('race')
        self.assertEqual(snapshots[20][0].request.quantity, 195)
        self.assertEqual(snapshots[21][1:], (65, True))
        self.assertTrue(checks[22][0])  # First-entry spacing still refers to the original BUY.
        self.assertFalse(checks[23][0])
        self.assertIn('AVOID_CHANGED_METRIC', checks[23][1])
        self.assertEqual(snapshots[23][1:], (65, True))
        self.assertEqual(snapshots[24][1:], (130, True))
        self.assertEqual(snapshots[25][0].status, OrderStatus.CANCELLED)
        self.assertEqual(snapshots[25][1:], (130, False))
        self.assertEqual(attempts, [20, 21, 22])
        self.assertEqual([(fill.side, fill.quantity) for fill in fills],
                         [(Side.BUY, 65), (Side.BUY, 65), (Side.SELL, 130)])
