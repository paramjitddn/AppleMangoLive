"""Entry response loss through the real FILE_PAPER resolver and journal."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_journal import IntentJournal, JournalError
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests import test_decision_lifecycle as lifecycle
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class EntrySubmissionTests(unittest.TestCase):
    def run_case(self, *, response='unknown', resolve='accept', fill_steps=(25, 27),
                 retries=(21, 22), stop=False, journal=False, notify=True,
                 withhold_fills=False, notify_unrelated=False, reject_then_retry=False,
                 pre_send_failure=False):
        start = lifecycle.START
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'entry.csv'
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(start + timedelta(seconds=i)).isoformat()},200,0\n' for i in range(36)), encoding='utf-8')
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
            cfg['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
            cfg['data_source']['filepath'] = str(path)
            cfg['risk']['first_trade_lots'] = 2
            cfg['performance']['instrumentation_enabled'] = False
            frozen = validate_and_freeze_config(cfg)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            components.source.file_simulator.tick_delay = 0
            record = {'snapshots': {}, 'buys': [], 'context_before_send': [], 'pre_send_error': None}
            intent = IntentJournal(Path(directory) / 'journal', account_id='PAPER',
                run_profile='FILE_PAPER', authorization_id='entry-test') if journal else None

            def liquidity(order, price, at):
                if order.request.side == Side.SELL or response == 'immediate':
                    return order.remaining_quantity
                return 0

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity, intent_journal=intent)
            trader.skip_excel_export = True
            provider, manager = trader.executor, trader.position_manager
            original_submit, original_fills = provider.submit, provider.fills
            first_order = None

            def submit(request):
                nonlocal first_order
                if request.side == Side.SELL:
                    return original_submit(request)
                record['buys'].append(request)
                record['context_before_send'].append(
                    trader._paper_working is not None and trader._paper_working.entry_request == request)
                if intent is not None:
                    self.assertIsNotNone(intent.state['entry_claim'])
                if response == 'timeout_before_accept':
                    raise TimeoutError('No submission result')
                first_order = original_submit(request, outcome_unknown=response not in (
                    'immediate', 'timeout_after_accept', 'partial_before_response', 'full_before_response'))
                if response == 'timeout_after_accept':
                    raise TimeoutError('Accepted but response lost')
                if response in ('partial_before_response', 'full_before_response'):
                    provider.fill(first_order.order_id, 200, request.created_at,
                                  quantity=65 if response == 'partial_before_response' else 130)
                    return first_order  # Delayed OPEN acknowledgement, newer fills already exist.
                if response == 'malformed':
                    return None
                if response == 'wrong_request':
                    return replace(first_order, request=replace(request, intent_id='unrelated'))
                if response == 'rejected':
                    return provider.resolve_submission(first_order.order_id, request.created_at,
                                                        accepted=False, reason='Definitive rejection')
                return first_order

            def evaluate(tick, *, entry_health, working_entry=None):
                if working_entry is not None:
                    working_entry.allowed = True
                step = int((tick.exchange_ts - start).total_seconds())
                attempts = (20, *retries, *((25,) if reject_then_retry else ()))
                if step in attempts and not trader.strategy.in_position:
                    trader.strategy._pending_decision = EntryDecision(
                        True, 2, 12.0, 'STANDARD', 'Entry outcome test',
                        {'entry_decision_id': f'entry-{step}'})
                    if step == 20:
                        trader.strategy._stage_entry_analysis(
                            timestamp=tick.exchange_ts, price=tick.price,
                            updated_tick=tick.to_strategy_mapping(), decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=tick.price, reason='Entry outcome test',
                        metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                  'connection_generation': entry_health.connection_generation})
                if step == 31 and trader.active_position_id:
                    return TradingSignal(action='CLOSE', price=tick.price, reason='Test exit')
                return None

            original_process = trader._process_engine_event
            current_step = 0
            def process(event):
                nonlocal current_step
                if isinstance(event, RawTickEngineEvent):
                    at = event.raw_tick['exchange_timestamp']
                    current_step = int((at - start).total_seconds())
                    if current_step == 22 and stop:
                        trader.stop('Test Stop')
                    if first_order is not None:
                        order = provider.get_order(first_order.order_id)
                        if current_step == 23 and notify_unrelated:
                            trader.notify_paper_entry_observation('other-intent', order)
                        if current_step == 24 and resolve is not None:
                            order = provider.resolve_submission(order.order_id, at,
                                accepted=resolve == 'accept', reason='' if resolve == 'accept' else 'Definitive rejection')
                            if stop and order.cancel_requested:
                                order = provider.confirm_cancel(order.order_id, at, filled_quantity=order.filled_quantity)
                            if notify:
                                trader.notify_paper_entry_observation(first_order.request.intent_id, order)
                        if current_step in fill_steps and order.working and order.status != OrderStatus.REJECTED:
                            execution = Fill(f'external-{current_step}', order.order_id, 'PAPER',
                                order.request.contract, Side.BUY, min(65, order.remaining_quantity), 200, at)
                            order = provider.apply_execution(execution, observed_at=at)
                            if notify:
                                trader.notify_paper_entry_observation(first_order.request.intent_id, order)
                        if current_step in (26, 28) and notify:
                            trader.notify_paper_entry_observation(first_order.request.intent_id, first_order)
                original_process(event)
                position = manager.positions.get(trader.active_position_id)
                record['snapshots'][current_step] = {
                    'quantity': 0 if position is None else position.current_quantity,
                    'decision': None if position is None else position.entry_decision_id,
                    'pending': trader._paper_working is not None,
                    'has_order_id': trader._paper_working is not None and trader._paper_working.order_id is not None,
                    'blockers': trader._completion_blockers(start + timedelta(seconds=current_step)),
                    'shutdown': trader._shutdown_requested,
                    'running': trader.is_running,
                }

            def fills():
                if withhold_fills and current_step < 27:
                    return ()
                return original_fills()

            with patch.object(provider, 'submit', side_effect=submit), \
                 patch.object(provider, 'fills', side_effect=fills), \
                 patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(trader, '_process_engine_event', side_effect=process), \
                 patch('socket.socket.connect', side_effect=AssertionError('Entry test must stay offline')):
                if pre_send_failure:
                    with patch.object(intent, '_save', side_effect=JournalError('Pre-send persistence failed')):
                        with self.assertRaises(JournalError):
                            trader.start()
                    record['pre_send_error'] = True
                else:
                    trader.start()
            if intent is not None:
                record['journal'] = intent.state
            record['fills'] = original_fills()
            record['funds'] = provider.funds()
            return trader, record

    def settled(self, trader):
        self.assertEqual(trader.finalization_errors, [])
        self.assertEqual(trader.completion_blockers, ())
        self.assertFalse(trader.position_manager.positions)

    def test_immediate_acceptance_keeps_normal_round_trip(self):
        trader, r = self.run_case(response='immediate', resolve=None, fill_steps=())
        self.settled(trader)
        self.assertEqual(len(r['buys']), 1)
        self.assertEqual(r['context_before_send'], [True])
        self.assertEqual(trader.entry_telemetry_written, 1)

    def test_unknown_then_accepted_entry_retains_original_decision_and_slot(self):
        trader, r = self.run_case()
        self.settled(trader)
        self.assertEqual(len(r['buys']), 1)
        self.assertEqual(r['snapshots'][21]['quantity'], 0)
        self.assertTrue(r['snapshots'][21]['pending'])
        self.assertTrue(r['snapshots'][21]['blockers'])
        self.assertEqual(r['snapshots'][24]['quantity'], 0)  # ACK is not a fill.
        self.assertEqual(r['snapshots'][25]['quantity'], 65)
        self.assertEqual(r['snapshots'][27]['quantity'], 130)
        self.assertEqual(r['snapshots'][27]['decision'], 'entry-20')
        self.assertEqual(trader.entry_telemetry_written, 1)

    def test_response_timeout_uses_explicit_identity_not_matching_book(self):
        trader, r = self.run_case(response='timeout_after_accept', notify_unrelated=True)
        self.settled(trader)
        self.assertFalse(r['snapshots'][23]['has_order_id'])
        self.assertEqual(r['snapshots'][23]['quantity'], 0)
        self.assertEqual(len(r['buys']), 1)
        self.assertEqual(trader.entry_telemetry_written, 1)

    def test_timeout_and_empty_book_remain_unresolved_without_resend(self):
        trader, r = self.run_case(response='timeout_before_accept', resolve=None, fill_steps=())
        self.assertEqual(len(r['buys']), 1)
        self.assertFalse(r['snapshots'][30]['has_order_id'])
        self.assertTrue(r['snapshots'][30]['blockers'])
        self.assertFalse(trader.position_manager.positions)
        self.assertTrue(any('execution_unresolved' in e for e in trader.finalization_errors))

    def test_malformed_and_wrong_request_responses_cannot_release_slot(self):
        for response in ('malformed', 'wrong_request'):
            with self.subTest(response=response):
                trader, r = self.run_case(response=response)
                self.settled(trader)
                self.assertFalse(r['snapshots'][23]['has_order_id'])
                self.assertEqual(len(r['buys']), 1)

    def test_partial_fill_before_delayed_ack_is_applied_once(self):
        trader, r = self.run_case(response='partial_before_response', fill_steps=(27,))
        self.settled(trader)
        self.assertEqual(r['snapshots'][20]['quantity'], 65)
        self.assertEqual(r['snapshots'][26]['quantity'], 65)
        self.assertEqual(r['snapshots'][27]['quantity'], 130)
        self.assertEqual(trader.entry_telemetry_written, 1)
        self.assertEqual(len(trader.position_manager.confirmed_executions), 3)

    def test_full_fill_before_delayed_ack_cannot_reactivate_entry(self):
        trader, r = self.run_case(response='full_before_response', resolve=None, fill_steps=())
        self.settled(trader)
        self.assertEqual(r['snapshots'][20]['quantity'], 130)
        self.assertFalse(r['snapshots'][20]['pending'])
        self.assertEqual(trader.entry_telemetry_written, 1)

    def test_fill_proves_acceptance_before_submission_ack(self):
        trader, r = self.run_case(resolve=None)
        self.settled(trader)
        self.assertEqual(r['snapshots'][25]['quantity'], 65)
        self.assertEqual(r['snapshots'][27]['quantity'], 130)
        self.assertEqual(len(r['buys']), 1)

    def test_terminal_fill_snapshot_waits_for_actual_execution_records(self):
        trader, r = self.run_case(withhold_fills=True)
        self.settled(trader)
        self.assertEqual(r['snapshots'][26]['quantity'], 0)
        self.assertTrue(r['snapshots'][26]['pending'])
        self.assertEqual(r['snapshots'][27]['quantity'], 130)

    def test_rejection_releases_entry_context_but_not_pilot_claim(self):
        trader, r = self.run_case(resolve='reject', fill_steps=(), journal=True, reject_then_retry=True)
        self.settled(trader)
        self.assertFalse(r['snapshots'][24]['pending'])
        self.assertEqual(len(r['buys']), 1)
        self.assertIsNotNone(r['journal']['entry_claim'])
        self.assertTrue(all(v['phase'] == 'TERMINAL' for v in r['journal']['orders'].values()))

    def test_ordinary_paper_rejection_allows_another_authorized_attempt(self):
        trader, r = self.run_case(response='rejected', resolve=None, fill_steps=(), retries=(), reject_then_retry=True)
        self.settled(trader)
        self.assertEqual(len(r['buys']), 2)
        self.assertFalse(trader.position_manager.positions)

    def test_journal_tracks_timeout_through_exact_confirmation_and_exit(self):
        trader, r = self.run_case(response='timeout_after_accept', journal=True)
        self.settled(trader)
        self.assertEqual(len(r['buys']), 1)
        self.assertEqual(trader.entry_telemetry_written, 1)
        self.assertTrue(all(v['phase'] == 'TERMINAL' for v in r['journal']['orders'].values()))
        self.assertAlmostEqual(sum(t.net_pnl for t in trader.position_manager.completed_trades),
                               float(r['funds'].cash - 100000))
        self.assertAlmostEqual(sum(t.commission for t in trader.position_manager.completed_trades),
                               float(r['funds'].charges_paid))

    def test_pre_send_journal_refusal_makes_no_provider_call(self):
        trader, r = self.run_case(journal=True, pre_send_failure=True)
        self.assertEqual(r['buys'], [])
        self.assertIsNone(trader._paper_working)

    def test_stop_stays_pending_until_original_entry_cancellation_is_known(self):
        trader, r = self.run_case(stop=True, fill_steps=())
        self.settled(trader)
        self.assertTrue(r['snapshots'][23]['shutdown'])
        self.assertTrue(r['snapshots'][23]['running'])
        self.assertTrue(r['snapshots'][23]['blockers'])
        self.assertEqual(r['fills'], ())
        self.assertEqual(len(r['buys']), 1)

    def test_stop_during_timeout_waits_for_explicit_original_identity(self):
        trader, r = self.run_case(response='timeout_after_accept', stop=True, fill_steps=())
        self.settled(trader)
        self.assertTrue(r['snapshots'][23]['blockers'])
        self.assertFalse(r['snapshots'][23]['has_order_id'])
        self.assertEqual(r['fills'], ())

    def test_stop_with_no_known_identity_never_claims_clean_completion(self):
        trader, r = self.run_case(response='timeout_before_accept', stop=True, resolve=None, fill_steps=())
        self.assertTrue(trader.completion_blockers)
        self.assertEqual(r['fills'], ())
        self.assertEqual(len(r['buys']), 1)


if __name__ == '__main__':
    unittest.main()
