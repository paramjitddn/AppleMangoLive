"""Intent durability, real paper integration and independent-process restart cases."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from myQuant.core.daily_risk import DailyRisk
from myQuant.live.execution_contract import OrderStatus, Side
from myQuant.live.execution_journal import IntentJournal, JournalError
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.profiles.stream_live import BrokerAccountView, BrokerExecutorNotEnabled
from myQuant.live.trader import LiveTrader, OperatorEngineEvent
from myQuant.tests.test_execution_contract import AT, request
from myQuant.tests import test_cutoff_execution as cutoff_cases
from myQuant.tests import test_decision_lifecycle as decision_cases
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.utils.config_helper import validate_and_freeze_config
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults


def open_journal(directory, **changes):
    options = dict(account_id='PAPER', run_profile='FILE_PAPER', authorization_id='pilot-1')
    options.update(changes)
    return IntentJournal(Path(directory), **options)


class ExecutionJournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.provider = PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))

    def journal(self, **changes):
        journal = open_journal(self.directory.name, **changes)
        self.addCleanup(journal.close)
        return journal

    def bought(self, journal):
        order = journal.submit(self.provider, request())
        order = self.provider.fill(order.order_id, 199, AT + timedelta(seconds=1))
        journal.observe_order(order)
        return order

    def test_claim_is_durable_before_gateway_is_called(self):
        journal = self.journal()
        original = self.provider.submit
        def submit(order):
            saved = json.loads(journal.path.read_text())
            self.assertEqual(saved['entry_claim'], order.intent_id)
            self.assertEqual(saved['orders'][order.intent_id]['phase'], 'UNKNOWN')
            return original(order)
        with patch.object(self.provider, 'submit', side_effect=submit):
            journal.submit(self.provider, request())

    def test_one_permission_survives_terminal_rejection_and_restart(self):
        journal = self.journal()
        journal.submit(self.provider, request(quantity=130000))
        journal.close()
        recovered = self.journal()
        with self.assertRaises(JournalError):
            recovered.submit(self.provider, request(intent_id='second'))
        self.assertEqual(len(self.provider.orders()), 1)

    def test_flatten_persists_until_all_known_order_outcomes_resolve(self):
        journal = self.journal()
        entry = journal.submit(self.provider, request())
        journal.request_flatten('Session End', AT)
        journal.cancel(self.provider, entry.order_id, AT)
        with self.assertRaises(JournalError):
            journal.clear_flatten()
        journal.close()
        recovered = self.journal()
        self.assertEqual(recovered.state['flatten']['reason'], 'Session End')
        cancelled = self.provider.confirm_cancel(entry.order_id, AT, filled_quantity=0)
        recovered.observe_order(cancelled)
        recovered.clear_flatten()
        self.assertIsNone(recovered.state['flatten'])

    def test_missing_ack_is_not_resolved_by_an_empty_book(self):
        journal = self.journal()
        with patch.object(self.provider, 'submit', side_effect=TimeoutError('Lost acknowledgement')):
            with self.assertRaises(TimeoutError):
                journal.submit(self.provider, request())
        journal.observe_orders(())
        self.assertTrue(journal.blockers())
        with self.assertRaises(JournalError):
            journal.submit(self.provider, request())

    def test_unknown_provider_response_does_not_certify_a_broker_order_id(self):
        journal = self.journal()
        submit = self.provider.submit
        with patch.object(self.provider, 'submit', side_effect=lambda order: submit(order, outcome_unknown=True)):
            result = journal.submit(self.provider, request())
        self.assertEqual(result.status, OrderStatus.SUBMISSION_UNKNOWN)
        action = journal.state['orders']['entry-1']
        self.assertEqual(action['phase'], 'UNKNOWN')
        self.assertIsNone(action['order_id'])
        self.assertTrue(journal.blockers())

    def test_cancel_timeout_is_not_automatically_retried(self):
        journal = self.journal()
        order = journal.submit(self.provider, request())
        with patch.object(self.provider, 'cancel', side_effect=TimeoutError('Lost cancel response')) as cancel:
            with self.assertRaises(TimeoutError):
                journal.cancel(self.provider, order.order_id, AT)
            journal.close()
            recovered = self.journal()
            recovered.cancel(self.provider, order.order_id, AT)
            self.assertEqual(cancel.call_count, 1)

    def test_partial_fill_during_cancel_uses_current_provider_quantity(self):
        journal = self.journal()
        order = journal.submit(self.provider, request())
        self.provider.fill(order.order_id, 199, AT, quantity=65)
        journal.request_flatten('Session End', AT)
        journal.cancel(self.provider, order.order_id, AT)
        terminal = self.provider.confirm_cancel(order.order_id, AT, filled_quantity=130)
        journal.observe_order(terminal)
        with self.assertRaises(JournalError):
            journal.submit(self.provider, request(intent_id='early-exit', side=Side.SELL))
        self.provider.fill(order.order_id, 199, AT, quantity=65)
        journal.observe_orders(self.provider.orders())
        sell = journal.submit(self.provider, request(intent_id='exit', side=Side.SELL))
        self.assertEqual(sell.request.quantity, 130)
        self.assertEqual(self.provider.account(AT).positions[0].quantity, 130)

    def test_working_exit_blocks_duplicate_after_restart(self):
        journal = self.journal()
        self.bought(journal)
        sell = request(intent_id='exit', side=Side.SELL, created_at=AT + timedelta(seconds=2))
        journal.submit(self.provider, sell)
        journal.close()
        recovered = self.journal()
        with self.assertRaises(JournalError):
            recovered.submit(self.provider, replace(sell, intent_id='duplicate'))
        self.assertEqual(len(self.provider.orders()), 2)

    def test_entry_write_failure_sends_no_buy(self):
        journal = self.journal()
        before = journal.path.read_bytes()
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
            with self.assertRaises(JournalError):
                journal.submit(self.provider, request())
        self.assertEqual(self.provider.orders(), ())
        self.assertEqual(journal.path.read_bytes(), before)
        self.assertIsNotNone(journal.entry_block_reason())

    def test_write_failure_allows_confirmed_risk_reduction(self):
        journal = self.journal()
        self.bought(journal)
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
            exit_order = journal.submit(self.provider, request(intent_id='exit', side=Side.SELL,
                                                             created_at=AT + timedelta(seconds=2)))
        self.assertEqual(exit_order.request.side, Side.SELL)
        self.assertIsNotNone(journal.fault)
        self.assertTrue(journal.blockers())

    def test_write_failure_does_not_prevent_entry_cancellation(self):
        journal = self.journal()
        order = journal.submit(self.provider, request())
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')):
            cancelled = journal.cancel(self.provider, order.order_id, AT)
        self.assertTrue(cancelled.cancel_requested)
        self.assertTrue(journal.fault)

    def test_corrupt_file_is_preserved_and_blocks_entries(self):
        journal = self.journal()
        path = journal.path
        journal.close()
        path.write_text('{truncated', encoding='utf-8')
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'):
            recovered = self.journal()
        with self.assertRaises(JournalError):
            recovered.submit(self.provider, request())
        self.assertEqual(path.read_text(), '{truncated')
        self.assertEqual(self.provider.orders(), ())

    def test_interrupted_temporary_write_does_not_replace_committed_state(self):
        journal = self.journal()
        self.bought(journal)
        journal.path.with_suffix('.json.tmp').write_text('{interrupted', encoding='utf-8')
        journal.close()
        recovered = self.journal()
        self.assertIsNone(recovered.fault)
        self.assertIsNotNone(recovered.state['entry_claim'])
        self.assertEqual(recovered.state['orders']['entry-1']['phase'], 'TERMINAL')

    def test_other_account_and_changed_pilot_cannot_reuse_permission(self):
        journal = self.journal()
        with self.assertRaises(JournalError):
            journal.submit(self.provider, request(account_id='OTHER'))
        journal.close()
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'):
            recovered = self.journal(authorization_id='new-pilot')
        self.assertTrue(recovered.fault)

    def test_daily_warning_and_allowance_survive_restart_without_tick_writes(self):
        journal = self.journal()
        risk = DailyRisk(5)
        risk.start(AT.date(), 100000)
        risk.assess(-5000, 0, True)
        risk.extend(500, 'allowance-1', AT.date().isoformat(), AT)
        journal.save_daily_risk(risk.state)
        original = journal.path.read_bytes()
        risk.assess(-4900, 0, True)
        journal.save_daily_risk(risk.state)
        self.assertEqual(journal.path.read_bytes(), original)
        journal.close()
        recovered = self.journal()
        restored = DailyRisk(5)
        restored.restore(recovered.state['daily_risk'], AT.date())
        self.assertTrue(restored.state['warning'])
        self.assertEqual(restored.limit, 5500)
        self.assertEqual(restored.state['starting_capital'], 100000)

    def test_engine_restores_risk_policy_and_recovery_ack_does_not_reset_it(self):
        journal = self.journal()
        risk = DailyRisk(5)
        risk.start(AT.date(), 200000)
        risk.assess(-10500, 0, True)
        risk.extend(250, 'allowance-1', AT.date().isoformat(), AT)
        journal.save_daily_risk(risk.state)
        journal.close()
        recovered = self.journal()
        fixture = decision_cases.DecisionLifecycleTests()
        fixture.setUp()
        trader = fixture.trader
        trader.intent_journal = recovered
        trader._journal_risk_restored = False
        trader._refresh_daily_risk(AT, True)
        trader._recovery_needs_operator = True
        trader.strategy.acknowledge_recovery = Mock()
        trader._process_operator_event(OperatorEngineEvent('ACKNOWLEDGE_RECOVERY', 'Operator'))
        restored = trader.position_manager.daily_risk
        self.assertEqual(restored.state['starting_capital'], 200000)
        self.assertEqual(restored.limit, 10250)
        self.assertTrue(restored.state['warning'])
        self.assertTrue(restored.state['paused'])
        self.assertFalse(trader._recovery_needs_operator)

    def test_broker_view_preserves_quantity_and_does_not_reconstruct_journal_exposure(self):
        journal = self.journal(run_profile='STREAM_LIVE')
        journal.submit(self.provider, request())
        view = BrokerAccountView.from_response({
            'account_id': 'PAPER', 'as_of': AT,
            'orders': ({'orderid': 'PAPER-000001', 'status': 'cancelled'},),
            'positions': ({'symboltoken': '12345', 'tradingsymbol': 'NIFTY', 'exchange': 'NFO',
                           'producttype': 'INTRADAY', 'netqty': '65'},),
        })
        journal.observe_broker_view(view)
        self.assertEqual(view.positions[0].net_quantity, 65)
        self.assertTrue(view.completion_blockers())
        self.assertNotIn('positions', journal.state)

    def test_live_executor_remains_locked(self):
        with self.assertRaisesRegex(RuntimeError, 'locked'):
            BrokerExecutorNotEnabled().preflight()

    def child(self, program, *args):
        environment = dict(os.environ)
        environment['PYTHONPATH'] = str(Path(__file__).resolve().parents[2])
        return subprocess.run([sys.executable, '-B', '-c', program, self.directory.name, *args],
                              capture_output=True, text=True, env=environment, timeout=30)

    def test_second_process_is_rejected_then_crash_releases_the_lock(self):
        program = '''
import os,sys
from pathlib import Path
from myQuant.live.execution_journal import IntentJournal,JournalError
try:
    j=IntentJournal(Path(sys.argv[1]),account_id='PAPER',run_profile='FILE_PAPER',authorization_id='pilot-1')
except JournalError:
    sys.exit(7)
os._exit(17)
'''
        journal = self.journal()
        self.assertEqual(self.child(program).returncode, 7)
        journal.close()
        self.assertEqual(self.child(program).returncode, 17)
        recovered = self.journal()
        self.assertIsNone(recovered.fault)

    def test_independent_process_restart_after_send_before_ack_never_resubmits(self):
        first = '''
import os,sys
from pathlib import Path
from unittest.mock import patch
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.paper_executor import PaperExecutor
from myQuant.tests.test_execution_contract import request
from myQuant.utils.config_helper import RunProfile,create_config_from_defaults
root=Path(sys.argv[1])
j=IntentJournal(root,account_id='PAPER',run_profile='FILE_PAPER',authorization_id='pilot-1')
provider=PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))
submit=provider.submit
def transmitted(order):
    submit(order)
    (root/'sent.txt').write_text('BUY')
    os._exit(17)
with patch.object(provider,'submit',side_effect=transmitted):
    j.submit(provider,request())
'''
        self.assertEqual(self.child(first).returncode, 17)
        second = '''
import json,sys
from pathlib import Path
from myQuant.live.execution_journal import IntentJournal,JournalError
from myQuant.live.paper_executor import PaperExecutor
from myQuant.tests.test_execution_contract import request
from myQuant.utils.config_helper import RunProfile,create_config_from_defaults
root=Path(sys.argv[1])
with IntentJournal(root,account_id='PAPER',run_profile='FILE_PAPER',authorization_id='pilot-1') as j:
    provider=PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))
    try:
        j.submit(provider,request())
    except JournalError:
        print(json.dumps({'orders':len(provider.orders()),'blockers':j.blockers()}))
'''
        result = self.child(second)
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state['orders'], 0)
        self.assertTrue(state['blockers'])
        self.assertEqual((Path(self.directory.name) / 'sent.txt').read_text(), 'BUY')

    def test_crash_before_send_retains_conservative_claim_after_restart(self):
        program = '''
import os,sys
from pathlib import Path
from unittest.mock import patch
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.paper_executor import PaperExecutor
from myQuant.tests.test_execution_contract import request
from myQuant.utils.config_helper import RunProfile,create_config_from_defaults
j=IntentJournal(Path(sys.argv[1]),account_id='PAPER',run_profile='FILE_PAPER',authorization_id='pilot-1')
provider=PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))
with patch.object(provider,'submit',side_effect=lambda request:os._exit(17)):
    j.submit(provider,request())
'''
        self.assertEqual(self.child(program).returncode, 17)
        recovered = self.journal()
        self.assertEqual(recovered.state['orders']['entry-1']['phase'], 'UNKNOWN')
        with self.assertRaises(JournalError):
            recovered.submit(self.provider, request(intent_id='another-entry'))
        self.assertEqual(self.provider.orders(), ())

    def test_fresh_process_uses_broker_partial_position_and_holds_working_exit(self):
        journal = self.journal()
        self.bought(journal)
        sell = journal.submit(self.provider, request(intent_id='exit', side=Side.SELL,
                                                     created_at=AT + timedelta(seconds=2)))
        journal.request_flatten('Session End', AT + timedelta(seconds=2))
        journal.close()
        program = '''
import json,sys
from pathlib import Path
from unittest.mock import Mock
from myQuant.live.execution_journal import IntentJournal,JournalError
from myQuant.live.profiles.stream_live import BrokerAccountView
from myQuant.tests.test_execution_contract import AT,request
from myQuant.live.execution_contract import Side
with IntentJournal(Path(sys.argv[1]),account_id='PAPER',run_profile='FILE_PAPER',authorization_id='pilot-1') as j:
    view=BrokerAccountView.from_response({'account_id':'PAPER','as_of':AT,
        'orders':({'orderid':sys.argv[2],'status':'open'},),
        'positions':({'symboltoken':'12345','tradingsymbol':'NIFTY','exchange':'NFO',
                      'producttype':'INTRADAY','netqty':'65'},)})
    j.observe_broker_view(view)
    gateway=Mock()
    gateway.orders.return_value=()
    try:
        j.submit(gateway,request(intent_id='duplicate',side=Side.SELL,quantity=65))
    except JournalError:
        print(json.dumps({'broker_quantity':view.positions[0].net_quantity,
                          'sends':gateway.submit.call_count,'flatten':j.state['flatten'],
                          'blockers':j.blockers()}))
'''
        result = self.child(program, sell.order_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads(result.stdout)
        self.assertEqual(saved['broker_quantity'], 65)
        self.assertEqual(saved['sends'], 0)
        self.assertEqual(saved['flatten']['reason'], 'Session End')
        self.assertTrue(saved['blockers'])

    def test_fresh_engine_resumes_flatten_without_an_entry_decision(self):
        journal = self.journal()
        journal.request_flatten('Session End', AT)
        journal.close()
        recovered = self.journal()
        path = Path(self.directory.name) / 'flat.csv'
        path.write_text('timestamp,price,volume\n' + f'{AT.isoformat()},200,0\n', encoding='utf-8')
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
        config['data_source']['filepath'] = str(path)
        config['performance']['instrumentation_enabled'] = False
        frozen = validate_and_freeze_config(config)
        components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
        trader = LiveTrader(frozen, components, paper_round_trip_contract=request().contract,
                            intent_journal=recovered)
        trader.skip_excel_export = True
        with patch.object(trader.strategy, 'evaluate_tick', side_effect=AssertionError('Recovered flatten must precede strategy')), \
             patch('socket.socket.connect', side_effect=AssertionError('Recovery test must stay offline')):
            trader.start()
        self.assertEqual(trader._shutdown_reason, 'Recovered Flatten')
        self.assertEqual(trader.finalization_errors, [])
        self.assertEqual(trader.executor.orders(), ())
        self.assertIsNone(recovered.state['flatten'])

    def test_fresh_simulator_cannot_certify_a_prior_paper_entry_as_flat(self):
        journal = self.journal()
        self.bought(journal)
        journal.request_flatten('Session End', AT)
        journal.close()
        recovered = self.journal()
        path = Path(self.directory.name) / 'fresh.csv'
        path.write_text('timestamp,price,volume\n' + f'{AT.isoformat()},200,0\n', encoding='utf-8')
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
        config['data_source']['filepath'] = str(path)
        config['performance']['instrumentation_enabled'] = False
        frozen = validate_and_freeze_config(config)
        components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
        trader = LiveTrader(frozen, components, paper_round_trip_contract=request().contract,
                            intent_journal=recovered)
        with self.assertRaisesRegex(RuntimeError, 'fresh simulator'):
            trader.start()
        trader.flush_entry_telemetry()
        self.assertEqual(recovered.state['flatten']['reason'], 'Session End')
        self.assertEqual(trader.executor.orders(), ())

    def test_real_resolver_journals_partial_entry_clock_exit_and_completion(self):
        journal = self.journal()
        original = LiveTrader.__init__
        def initialize(trader, *args, **kwargs):
            kwargs['intent_journal'] = journal
            original(trader, *args, **kwargs)
        with patch.object(LiveTrader, '__init__', new=initialize):
            trader, snapshots = cutoff_cases.CutoffExecutionTests().run_scenario(
                cancellation='missing_fill', clock=True, partial_exit=True)
        saved = json.loads(journal.path.read_text())
        self.assertIsNotNone(saved['entry_claim'])
        self.assertIsNone(saved['flatten'])
        self.assertTrue(all(action['phase'] == 'TERMINAL' for action in saved['orders'].values()))
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 130)

    def test_journal_allows_tp1_and_tp2_to_finish_in_partial_fills(self):
        journal = self.journal()
        original = LiveTrader.__init__
        def initialize(trader, *args, **kwargs):
            kwargs['intent_journal'] = journal
            original(trader, *args, **kwargs)
        with patch.object(LiveTrader, '__init__', new=initialize):
            decision_cases.PaperProviderRoundTripTests().test_pending_entry_tp1_and_tp2_fills_reconcile_through_the_resolver()
        self.assertEqual(len(journal.state['orders']), 4)
        self.assertTrue(all(action['phase'] == 'TERMINAL' for action in journal.state['orders'].values()))
        self.assertIsNone(journal.state['flatten'])


if __name__ == '__main__':
    unittest.main()
