"""Lost and delayed SELL responses through the real offline FILE_PAPER resolver."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.core.metric_failure_exit import trigger
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests import test_decision_lifecycle as lifecycle
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class ExitSubmissionTests(unittest.TestCase):
    def run_case(self, *, response='unknown', resolve='accept', fills=(25, 27),
                 stop=False, notify=True, withhold=False, unrelated=False,
                 race_cancel=False, journal=False, journal_fault=False, tp1=False,
                 adverse_before_ack=False, read_failure=False, retry_buy=False):
        start = lifecycle.START
        lots = 4 if tp1 else 2
        prices = ({i: 202 for i in range(21, 31)} | {31: 205}) if tp1 else {}
        if race_cancel:
            prices.update({i: 199 for i in range(25, 36)})
        if adverse_before_ack:
            prices.update({22: 199, 23: 199})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'exits.csv'
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(start + timedelta(seconds=i)).isoformat()},{prices.get(i, 200)},0\n'
                for i in range(36)), encoding='utf-8')
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
            cfg['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
            cfg['data_source']['filepath'] = str(path)
            cfg['risk']['first_trade_lots'] = lots
            cfg['performance']['instrumentation_enabled'] = False
            frozen = validate_and_freeze_config(cfg)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            components.source.file_simulator.tick_delay = 0
            intent = IntentJournal(Path(directory) / 'journal', account_id='PAPER',
                run_profile='FILE_PAPER', authorization_id='exit-test') if journal else None
            first_order = None
            record = {'snapshots': {}, 'sells': [], 'context_before_send': [], 'cancel_races': 0,
                      'read_count': 0, 'read_failures': 0}

            def liquidity(order, price, at):
                if read_failure == 'between_checks' and at == start + timedelta(seconds=23):
                    return order.remaining_quantity
                if order.request.side == Side.BUY or (response == 'immediate' and not race_cancel) or len(record['sells']) > 1:
                    return order.remaining_quantity
                return 0

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity, intent_journal=intent)
            trader.skip_excel_export = True
            provider, manager = trader.executor, trader.position_manager
            original_submit, original_fills = provider.submit, provider.fills
            original_cancel, original_get = provider.confirm_cancel, provider.get_order
            current_step = 0

            def get_order(order_id):
                if current_step == 23 and first_order is not None and order_id == first_order.order_id:
                    record['read_count'] += 1
                    if read_failure is True or (read_failure == 'between_checks' and record['read_count'] == 5):
                        record['read_failures'] += 1
                        raise ConnectionError('Temporary paper provider read failure')
                return original_get(order_id)

            def submit(request):
                nonlocal first_order
                if request.side == Side.BUY:
                    return original_submit(request)
                record['sells'].append(request)
                if first_order is not None:
                    return original_submit(request)
                working = trader._paper_working
                record['context_before_send'].append(
                    working is not None and getattr(working, 'exit_request', None) == request)
                if response == 'timeout_before_accept':
                    raise TimeoutError('No submission result')
                first_order = original_submit(request, outcome_unknown=response in ('unknown', 'rejected'))
                if response == 'timeout_after_accept':
                    raise TimeoutError('Accepted but response lost')
                if response in ('partial_before_response', 'full_before_response'):
                    provider.fill(first_order.order_id, request.limit_price, request.created_at,
                        quantity=65 if response == 'partial_before_response' else request.quantity)
                    return first_order  # Delayed OPEN response, not the current provider view.
                if response == 'malformed':
                    return None
                if response == 'wrong_request':
                    return replace(first_order, request=replace(request, intent_id='unrelated'))
                if response == 'rejected':
                    return provider.resolve_submission(first_order.order_id, request.created_at,
                                                        accepted=False, reason='Definitive rejection')
                return first_order

            def confirm_cancel(order_id, at, *, filled_quantity):
                if race_cancel and first_order is not None and order_id == first_order.order_id:
                    order = original_get(order_id)
                    if order.working and order.filled_quantity == 0:
                        if race_cancel != 'delayed':
                            provider.fill(order_id, order.request.limit_price, at, quantity=65)
                        filled_quantity = 65
                        record['cancel_races'] += 1
                return original_cancel(order_id, at, filled_quantity=filled_quantity)

            def evaluate(tick, *, entry_health):
                step = int((tick.exchange_ts - start).total_seconds())
                if step == 20:
                    trader.strategy._pending_decision = EntryDecision(
                        True, lots, 12.0, 'STANDARD', 'Exit response test',
                        {'entry_decision_id': 'exit-test-entry'})
                    trader.strategy._stage_entry_analysis(
                        timestamp=tick.exchange_ts, price=tick.price,
                        updated_tick=tick.to_strategy_mapping(), decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=tick.price, reason='Exit response test',
                        metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                  'connection_generation': entry_health.connection_generation})
                if not tp1 and step == 21 and trader.active_position_id:
                    return TradingSignal(action='CLOSE', price=tick.price, reason='Metric Exit: test')
                if retry_buy and step == 22:
                    return TradingSignal(action='BUY', price=tick.price, reason='Must remain blocked',
                        metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                  'connection_generation': entry_health.connection_generation})
                return None

            original_process = trader._process_engine_event
            def process(event):
                nonlocal current_step
                if isinstance(event, RawTickEngineEvent):
                    at = event.raw_tick['exchange_timestamp']
                    current_step = int((at - start).total_seconds())
                    if stop and current_step in (22, 23):
                        trader.stop('Test Stop')
                    if first_order is not None:
                        order = original_get(first_order.order_id)
                        if (race_cancel == 'delayed' and current_step == 27
                                and order.cancel_confirmed_filled_quantity == 65):
                            execution = Fill('cancel-race-delayed', order.order_id, 'PAPER',
                                order.request.contract, Side.SELL, 65, order.request.limit_price,
                                start + timedelta(seconds=25))
                            order = provider.apply_execution(execution, observed_at=at)
                        if current_step == 23 and unrelated:
                            trader.notify_paper_exit_observation('other-intent', order)
                        if current_step == 24 and resolve is not None:
                            order = provider.resolve_submission(order.order_id, at,
                                accepted=resolve == 'accept', reason='' if resolve == 'accept' else 'Rejected')
                            if notify:
                                trader.notify_paper_exit_observation(first_order.request.intent_id, order)
                        if current_step in fills and order.working:
                            execution = Fill(f'external-{current_step}', order.order_id, 'PAPER',
                                order.request.contract, Side.SELL, min(65, order.remaining_quantity),
                                order.request.limit_price, at)
                            order = provider.apply_execution(execution, observed_at=at)
                            if notify:
                                trader.notify_paper_exit_observation(first_order.request.intent_id, order)
                        if current_step in (26, 28) and notify:
                            trader.notify_paper_exit_observation(first_order.request.intent_id, first_order)
                            trader.notify_paper_exit_observation(first_order.request.intent_id, first_order)
                original_process(event)
                position = manager.positions.get(trader.active_position_id)
                eligible = False
                if position is not None and tp1:
                    eligible = trigger([{'exit_rule_id': 'pre', 'trigger': 'NEGATIVE_EMA_PRE_TP1'}],
                        {'metric_exit_rule_ids': ['pre']}, position, {'fast_ema': 1, 'slow_ema': 2}, 200) == 'pre'
                record['snapshots'][current_step] = {
                    'quantity': 0 if position is None else position.current_quantity,
                    'tp1': None if position is None else position.tp_executed[0],
                    'stop': None if position is None else position.stop_loss_price,
                    'cts_leg': None if position is None else position.cts_current_leg_index,
                    'metric_eligible': eligible,
                    'pending': trader._paper_working is not None,
                    'has_order_id': trader._paper_working is not None and trader._paper_working.order_id is not None,
                    'blockers': trader._completion_blockers(start + timedelta(seconds=current_step)),
                    'flatten': trader._flatten_reason,
                    'running': trader.is_running,
                }

            def visible_fills():
                actual = original_fills()
                if withhold and current_step < 27:
                    return tuple(fill for fill in actual if fill.side != Side.SELL)
                return actual

            if journal_fault:
                original_save = intent._save
                def save(state, *, required=False):
                    has_exit = any(item['request']['side'] == 'SELL' for item in state['orders'].values())
                    if has_exit and not intent.fault:
                        with patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
                            return original_save(state, required=required)
                    return original_save(state, required=required)
                save_context = patch.object(intent, '_save', side_effect=save)
            else:
                from contextlib import nullcontext
                save_context = nullcontext()

            with save_context, patch.object(provider, 'submit', side_effect=submit), \
                 patch.object(provider, 'fills', side_effect=visible_fills), \
                 patch.object(provider, 'get_order', side_effect=get_order), \
                 patch.object(provider, 'confirm_cancel', side_effect=confirm_cancel), \
                 patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(trader.strategy, 'on_position_closed', wraps=trader.strategy.on_position_closed) as closed, \
                 patch.object(trader, '_process_engine_event', side_effect=process), \
                 patch('socket.socket.connect', side_effect=AssertionError('Exit test must stay offline')):
                trader.start()
                record['closed_callbacks'] = closed.call_count
            record['fills'] = original_fills()
            record['funds'] = provider.funds()
            record['orders'] = provider.orders()
            if intent is not None:
                record['journal'] = intent.state
                record['journal_fault'] = intent.fault
            return trader, record

    def settled(self, trader, record):
        self.assertEqual(trader.finalization_errors, [])
        self.assertEqual(trader.completion_blockers, ())
        self.assertFalse(trader.position_manager.positions)
        self.assertEqual(record['closed_callbacks'], 1)
        self.assertAlmostEqual(sum(t.net_pnl for t in trader.position_manager.completed_trades),
                               float(record['funds'].cash - 100000))
        self.assertAlmostEqual(sum(t.commission for t in trader.position_manager.completed_trades),
                               float(record['funds'].charges_paid))

    def test_immediate_acknowledgment_is_an_ordinary_round_trip(self):
        trader, r = self.run_case(response='immediate', resolve=None, fills=())
        self.settled(trader, r)
        self.assertEqual(len(r['sells']), 1)
        self.assertEqual(r['context_before_send'], [True])

    def test_unknown_response_occupies_slot_until_actual_fills(self):
        trader, r = self.run_case()
        self.settled(trader, r)
        self.assertEqual(len(r['sells']), 1)
        self.assertEqual(r['snapshots'][22]['quantity'], 130)
        self.assertTrue(r['snapshots'][22]['pending'])
        self.assertEqual(r['snapshots'][24]['quantity'], 130)
        self.assertEqual(r['snapshots'][25]['quantity'], 65)
        self.assertEqual(r['snapshots'][27]['quantity'], 0)
        self.assertEqual(r['closed_callbacks'], 1)

    def test_lost_response_and_repeated_stop_never_resend_unknown_sell(self):
        trader, r = self.run_case(response='timeout_after_accept', stop=True, unrelated=True,
                                  adverse_before_ack=True)
        self.settled(trader, r)
        self.assertEqual(len(r['sells']), 1)
        self.assertFalse(r['snapshots'][23]['has_order_id'])
        self.assertEqual(r['snapshots'][23]['quantity'], 130)
        self.assertTrue(r['snapshots'][23]['flatten'])
        self.assertTrue(r['snapshots'][23]['running'])

    def test_unresolved_exit_blocks_another_entry(self):
        trader, r = self.run_case(retry_buy=True)
        self.settled(trader, r)
        self.assertTrue(r['snapshots'][22]['pending'])
        self.assertEqual(r['snapshots'][22]['quantity'], 130)
        self.assertEqual(len([order for order in r['orders'] if order.request.side == Side.BUY]), 1)
        self.assertEqual(len(r['sells']), 1)

    def test_exit_observation_hook_is_restricted_to_explicit_file_paper(self):
        _, r = self.run_case(response='immediate', resolve=None, fills=())
        order = r['orders'][-1]
        for profile, explicit_contract in (('STREAM_LIVE', contract()),
                                           ('STREAM_PAPER', contract()), ('FILE_PAPER', None)):
            with self.subTest(profile=profile, contract=explicit_contract):
                trader = LiveTrader.__new__(LiveTrader)
                trader.config = {'run_profile': profile}
                trader._paper_round_trip_contract = explicit_contract
                with self.assertRaises(ValueError):
                    trader.notify_paper_exit_observation(order.request.intent_id, order)

    def test_known_unknown_order_ignores_adverse_ticks_until_acceptance(self):
        trader, r = self.run_case(stop=True, adverse_before_ack=True)
        self.settled(trader, r)
        self.assertTrue(r['snapshots'][23]['has_order_id'])
        self.assertEqual(r['snapshots'][23]['quantity'], 130)
        self.assertEqual(len(r['sells']), 1)

    def test_temporary_order_read_failure_keeps_the_working_exit(self):
        trader, r = self.run_case(read_failure=True)
        self.settled(trader, r)
        self.assertTrue(r['snapshots'][23]['pending'])
        self.assertEqual(r['snapshots'][23]['quantity'], 130)
        self.assertEqual(len(r['sells']), 1)

    def test_read_failure_between_order_checks_cannot_create_a_fill(self):
        trader, r = self.run_case(response='open', resolve=None, read_failure='between_checks')
        self.settled(trader, r)
        self.assertEqual(r['read_failures'], 1)
        self.assertEqual(r['snapshots'][23]['quantity'], 130)
        self.assertTrue(r['snapshots'][23]['pending'])
        self.assertEqual(len(r['sells']), 1)
        self.assertEqual([fill.quantity for fill in r['fills'] if fill.side == Side.SELL], [65, 65])

    def test_no_identity_and_empty_sell_book_remain_unresolved(self):
        trader, r = self.run_case(response='timeout_before_accept', resolve=None, fills=(), stop=True)
        self.assertEqual(len(r['sells']), 1)
        self.assertFalse(r['snapshots'][30]['has_order_id'])
        self.assertEqual(r['snapshots'][30]['quantity'], 130)
        self.assertTrue(r['snapshots'][30]['flatten'])
        self.assertTrue(trader.completion_blockers)
        self.assertTrue(any('execution_unresolved' in e for e in trader.finalization_errors))

    def test_malformed_or_mismatched_response_waits_for_exact_identity(self):
        for response in ('malformed', 'wrong_request'):
            with self.subTest(response=response):
                trader, r = self.run_case(response=response, unrelated=True)
                self.settled(trader, r)
                self.assertEqual(len(r['sells']), 1)
                self.assertFalse(r['snapshots'][23]['has_order_id'])

    def test_partial_fill_before_old_ack_is_applied_once(self):
        trader, r = self.run_case(response='partial_before_response', resolve=None, fills=(27,))
        self.settled(trader, r)
        self.assertEqual(r['snapshots'][21]['quantity'], 65)
        self.assertEqual(r['snapshots'][26]['quantity'], 65)
        self.assertEqual(r['snapshots'][27]['quantity'], 0)
        self.assertEqual(len(r['fills']), 3)
        self.assertEqual(len(trader.position_manager.completed_trades), 2)

    def test_full_fill_before_old_ack_cannot_reopen_the_exit(self):
        trader, r = self.run_case(response='full_before_response', resolve=None, fills=())
        self.settled(trader, r)
        self.assertEqual(r['snapshots'][21]['quantity'], 0)
        self.assertFalse(r['snapshots'][21]['pending'])
        self.assertEqual(len(r['sells']), 1)

    def test_terminal_order_waits_for_actual_execution_records(self):
        trader, r = self.run_case(fills=(25, 26), withhold=True)
        self.settled(trader, r)
        self.assertEqual(r['snapshots'][26]['quantity'], 130)
        self.assertTrue(r['snapshots'][26]['pending'])
        self.assertTrue(r['snapshots'][26]['blockers'])
        self.assertEqual(r['snapshots'][27]['quantity'], 0)
        self.assertFalse(r['snapshots'][27]['pending'])

    def test_fill_racing_cancellation_reduces_the_next_order(self):
        trader, r = self.run_case(response='immediate', resolve=None, fills=(), stop=True, race_cancel=True)
        self.settled(trader, r)
        self.assertEqual(r['cancel_races'], 1)
        self.assertEqual([order.quantity for order in r['sells']], [130, 65])
        self.assertEqual([fill.quantity for fill in r['fills'] if fill.side == Side.SELL], [65, 65])
        self.assertTrue(all(not order.working for order in r['orders']))

    def test_cancel_confirmation_waits_for_its_delayed_fill_record(self):
        trader, r = self.run_case(response='immediate', resolve=None, fills=(), stop=True, race_cancel='delayed')
        self.settled(trader, r)
        self.assertEqual(r['cancel_races'], 1)
        self.assertEqual(r['snapshots'][26]['quantity'], 130)
        self.assertTrue(r['snapshots'][26]['pending'])
        self.assertTrue(r['snapshots'][26]['flatten'])
        self.assertEqual([order.quantity for order in r['sells']], [130, 65])
        self.assertEqual([fill.quantity for fill in r['fills'] if fill.side == Side.SELL], [65, 65])

    def test_rejected_full_metric_exit_remains_armed(self):
        trader, r = self.run_case(response='rejected', resolve=None, fills=())
        self.settled(trader, r)
        self.assertEqual(r['snapshots'][21]['quantity'], 130)
        self.assertEqual([order.quantity for order in r['sells']], [130, 130])
        self.assertEqual([fill.quantity for fill in r['fills'] if fill.side == Side.SELL], [130])

    def test_delayed_rejection_keeps_flatten_active_and_can_exit_confirmed_remainder(self):
        trader, r = self.run_case(resolve='reject', fills=(), stop=True)
        self.settled(trader, r)
        self.assertEqual(r['snapshots'][23]['quantity'], 130)
        self.assertTrue(r['snapshots'][23]['flatten'])
        self.assertEqual([order.quantity for order in r['sells']], [130, 130])
        self.assertEqual([fill.quantity for fill in r['fills'] if fill.side == Side.SELL], [130])

    def test_journal_tracks_one_unknown_sell_without_changing_pilot_claim(self):
        trader, r = self.run_case(response='timeout_after_accept', journal=True)
        self.settled(trader, r)
        self.assertEqual(len(r['sells']), 1)
        self.assertIsNotNone(r['journal']['entry_claim'])
        self.assertTrue(all(v['phase'] == 'TERMINAL' for v in r['journal']['orders'].values()))

    def test_failed_journal_write_still_allows_verified_paper_exit(self):
        trader, r = self.run_case(response='immediate', resolve=None, fills=(), journal=True, journal_fault=True)
        self.assertEqual(len(r['sells']), 1)
        self.assertEqual([f.quantity for f in r['fills'] if f.side == Side.SELL], [130])
        self.assertIsNotNone(r['journal_fault'])
        self.assertTrue(trader.completion_blockers)
        self.assertFalse(trader.position_manager.positions)

    def test_tp1_requires_full_allocation_then_tp2_exits_the_remainder(self):
        trader, r = self.run_case(response='partial_before_response', resolve=None, fills=(27,), tp1=True)
        self.settled(trader, r)
        for step in (21, 26):
            self.assertEqual(r['snapshots'][step]['quantity'], 195)
            self.assertFalse(r['snapshots'][step]['tp1'])
            self.assertTrue(r['snapshots'][step]['metric_eligible'])
            self.assertEqual(r['snapshots'][step]['stop'], 188)
            self.assertEqual(r['snapshots'][step]['cts_leg'], 0)
        self.assertEqual(r['snapshots'][27]['quantity'], 130)
        self.assertTrue(r['snapshots'][27]['tp1'])
        self.assertFalse(r['snapshots'][27]['metric_eligible'])
        self.assertEqual(r['snapshots'][27]['stop'], 200)
        self.assertEqual(r['snapshots'][27]['cts_leg'], 1)
        self.assertEqual([(t.exit_reason, t.quantity) for t in trader.position_manager.completed_trades],
                         [('Take Profit 1', 65), ('Take Profit 1', 65), ('Take Profit 2', 130)])


if __name__ == '__main__':
    unittest.main()
