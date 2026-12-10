"""Real trader/PM/provider cases for shared completion and persistent intent."""
from dataclasses import replace
from datetime import timedelta
from queue import SimpleQueue
import threading
import unittest
from unittest.mock import Mock, patch

from myQuant.core.events import TradingSignal
from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_updates import ExecutionReconciliationRequired
from myQuant.live.trader import ConnectionEngineEvent, OperatorEngineEvent
from myQuant.tests import test_decision_lifecycle as baseline
from myQuant.tests.test_execution_contract import ENTRY_CASH_HOLD, request


class FlattenCompletionTests(unittest.TestCase):
    def setUp(self) -> None:
        # Reuse the established real-trader/PM fixture; the imported module is
        # not a second TestCase base and its tests are not collected twice.
        self.fixture = baseline.DecisionLifecycleTests()
        self.fixture.setUp()
        self.trader = self.fixture.trader
        self.provider = self.trader.executor
        self.now = self.fixture.at
        self.trader.last_processed_time = self.now
        self.fixture.health.operator_critical = False
        self.fixture.health.critical_reason = None
        self.trader.feed_health_monitor.on_clock = lambda **kw: self.fixture.health
        self.trader._critical_health_announced = False

    def entry(self, *, unknown=True):
        return self.provider.submit(request(created_at=self.now), outcome_unknown=unknown)

    def stop(self) -> None:
        self.trader._begin_graceful_shutdown(reason='Operator Stop', trigger_time=self.now)

    def flatten(self) -> None:
        self.trader._process_operator_event(OperatorEngineEvent(command='FLATTEN', reason='Manual Flatten'))

    def clock(self, seconds):
        self.trader._process_clock_event(self.now + timedelta(seconds=seconds))

    def finalization_fixture(self) -> None:
        self.trader._finalization_started = False
        self.trader._shutdown_complete = threading.Event()
        self.trader.finalization_errors = []
        self.trader.results_exporter = None
        self.trader.skip_excel_export = True
        self.trader.last_export_path = None
        self.trader.source = Mock()
        self.trader.source.get_tick_capture_status.return_value = None
        self.trader.strategy.on_session_end = Mock()
        self.trader.strategy.log_entry_source_audit = Mock()
        self.trader.flush_entry_telemetry = Mock()
        self.trader._generate_performance_report = Mock()
        self.trader._log_export_trade_summary = Mock()

    def test_empty_current_books_are_settled(self) -> None:
        self.assertEqual(self.trader._completion_blockers(self.now), ())

    def test_empty_provider_does_not_hide_a_legacy_paper_position(self) -> None:
        self.fixture.open()
        self.assertEqual(self.provider.account(self.now).positions, ())
        self.assertTrue(self.trader._completion_blockers(self.now))

    def test_orphan_position_manager_exposure_prevents_completion(self) -> None:
        self.fixture.open()
        self.trader.active_position_id = None
        self.stop()
        self.assertTrue(self.trader.is_running)
        self.assertTrue(self.trader.completion_blockers)

    def test_unknown_submission_blocks_stop_and_receives_one_cancel_request(self) -> None:
        order = self.entry()
        with patch.object(self.provider, 'cancel', wraps=self.provider.cancel) as cancel:
            self.stop()
            self.clock(1)
            self.clock(2)
        self.assertEqual(cancel.call_count, 1)
        self.assertTrue(self.provider.get_order(order.order_id).cancel_requested)
        self.assertTrue(self.trader.is_running)
        self.assertIsNotNone(self.trader._flatten_reason)

    def test_clock_finishes_stop_after_definitive_entry_rejection_without_another_tick(self) -> None:
        order = self.entry()
        self.stop()
        self.provider.resolve_submission(order.order_id, self.now + timedelta(seconds=1),
                                         accepted=False, reason='Definitive rejection')
        self.clock(1)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.trader.completion_blockers, ())

    def test_cancel_exception_does_not_trigger_an_automatic_retry(self) -> None:
        self.entry()
        with patch.object(self.provider, 'cancel', side_effect=TimeoutError('Outcome unknown')) as cancel:
            self.stop()
            self.clock(1)
            self.stop()
            self.clock(2)
        self.assertEqual(cancel.call_count, 1)
        self.assertTrue(self.trader.is_running)
        self.assertIsNotNone(self.trader._flatten_reason)

    def test_cancel_rejection_does_not_trigger_an_automatic_retry(self) -> None:
        order = self.entry()
        with patch.object(self.provider, 'cancel', wraps=self.provider.cancel) as cancel:
            self.stop()
            self.provider.reject_cancel(order.order_id, self.now + timedelta(seconds=1), reason='Rejected')
            self.clock(1)
            self.clock(2)
        self.assertEqual(cancel.call_count, 1)
        self.assertTrue(self.trader.is_running)

    def test_newer_order_view_waits_for_clock_without_consuming_cancel_attempt(self) -> None:
        order = self.provider.submit(request(created_at=self.now + timedelta(seconds=2)), outcome_unknown=True)
        with patch.object(self.provider, 'cancel', wraps=self.provider.cancel) as cancel:
            self.stop()
            self.assertEqual(cancel.call_count, 0)
            self.assertEqual(self.trader._flatten_cancel_attempted, set())
            self.clock(3)
        self.assertEqual(cancel.call_count, 1)
        self.assertTrue(self.provider.get_order(order.order_id).cancel_requested)

    def test_cancel_request_alone_cannot_complete_stop(self) -> None:
        order = self.entry(unknown=False)
        self.stop()
        self.clock(1)
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.provider.get_order(order.order_id).status, OrderStatus.OPEN)
        self.assertEqual(self.provider.account(self.now + timedelta(seconds=1)).funds.reserved, ENTRY_CASH_HOLD)

    def test_confirmed_zero_fill_cancellation_allows_stop(self) -> None:
        order = self.entry()
        self.stop()
        self.provider.confirm_cancel(order.order_id, self.now + timedelta(seconds=1), filled_quantity=0)
        self.clock(1)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.trader.completion_blockers, ())

    def test_session_cutoff_does_not_stop_with_an_unresolved_entry(self) -> None:
        order = self.entry()
        self.fixture.tick.exchange_ts = self.now.replace(hour=9, minute=40, second=0)
        self.fixture.tick.ingest_ts = self.fixture.tick.exchange_ts
        self.fixture.process(201.0, 'BUY')
        self.assertTrue(self.trader._shutdown_requested)
        self.assertTrue(self.trader.is_running)
        self.assertTrue(self.provider.get_order(order.order_id).cancel_requested)
        self.assertNotIn('evaluated', self.fixture.events)

    def test_settled_stop_does_not_require_healthy_market_quotes(self) -> None:
        self.fixture.health.price_exit_allowed = False
        self.stop()
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.trader.completion_blockers, ())

    def test_cancel_confirmation_waits_for_execution_records_and_actual_exposure(self) -> None:
        order = self.entry()
        self.stop()
        self.provider.confirm_cancel(order.order_id, self.now + timedelta(seconds=2), filled_quantity=65)
        self.clock(2)
        self.assertTrue(self.trader.is_running)
        self.assertTrue(any('execution records' in value for value in self.trader.completion_blockers))
        event = Fill('late', order.order_id, 'PAPER', order.request.contract, Side.BUY,
                     65, 199, self.now + timedelta(seconds=1))
        self.provider.apply_execution(event, observed_at=self.now + timedelta(seconds=3))
        self.clock(3)
        self.assertTrue(self.trader.is_running)
        self.assertTrue(any('exposure' in value for value in self.trader.completion_blockers))
        # Provider exit routing is not migrated by this gate. Drive its real
        # execution explicitly, then verify the engine can recognize completion.
        sell = self.provider.submit(request(intent_id='exit', side=Side.SELL, quantity=65,
                                            created_at=self.now + timedelta(seconds=4)))
        self.provider.fill(sell.order_id, 200, self.now + timedelta(seconds=4))
        self.clock(4)
        self.assertFalse(self.trader.is_running)
        self.assertFalse(self.provider.reconciliation_required)

    def test_filled_provider_position_blocks_completion_with_no_local_position_id(self) -> None:
        order = self.entry(unknown=False)
        self.provider.fill(order.order_id, 199, self.now)
        self.stop()
        self.assertIsNone(self.trader.active_position_id)
        self.assertTrue(self.trader.is_running)
        self.assertTrue(self.trader.completion_blockers)

    def test_pending_exit_blocks_completion_even_if_position_snapshot_looks_empty(self) -> None:
        order = self.entry(unknown=False)
        self.provider.fill(order.order_id, 199, self.now)
        self.provider.submit(request(intent_id='exit', side=Side.SELL, created_at=self.now))
        real = self.provider.account(self.now)
        with patch.object(self.provider, 'account', return_value=replace(real, positions=())):
            blockers = self.trader._completion_blockers(self.now)
        self.assertTrue(any('outstanding' in value for value in blockers))

    def test_reconciliation_halt_blocks_completion_while_flat(self) -> None:
        bogus = Fill('unknown', 'unknown-order', 'PAPER', request().contract, Side.BUY, 65, 199, self.now)
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(bogus, observed_at=self.now)
        self.stop()
        self.assertTrue(self.trader.is_running)
        self.assertTrue(any('reconciliation' in value for value in self.trader.completion_blockers))

    def test_failed_provider_read_is_unknown_not_flat(self) -> None:
        with patch.object(self.provider, 'account', side_effect=RuntimeError('Unavailable')):
            self.stop()
        self.assertTrue(self.trader.is_running)
        self.assertTrue(any('unavailable' in value for value in self.trader.completion_blockers))

    def test_stale_provider_snapshot_cannot_certify_flatness(self) -> None:
        stale = replace(self.provider.account(self.now), observed_at=self.now - timedelta(seconds=1))
        with patch.object(self.provider, 'account', return_value=stale):
            self.stop()
        self.assertTrue(self.trader.is_running)
        self.assertTrue(self.trader.completion_blockers)

    def test_missing_observation_time_is_unknown_not_flat(self) -> None:
        self.assertTrue(self.trader._completion_blockers(None))

    def test_manual_flatten_finishes_and_leaves_engine_running(self) -> None:
        self.fixture.open()
        self.fixture.process(201.0)
        self.flatten()
        self.assertFalse(self.fixture.manager.positions)
        self.assertIsNone(self.trader._flatten_reason)
        self.assertTrue(self.trader.is_running)
        self.assertFalse(self.trader._shutdown_requested)
        before = self.fixture.events.count('evaluated')
        self.fixture.process(201.0)
        self.assertEqual(self.fixture.events.count('evaluated'), before + 1)

    def test_flatten_waits_for_trusted_quote_and_does_not_execute_a_stale_buy_signal(self) -> None:
        self.fixture.open()
        self.fixture.health.price_exit_allowed = False
        self.flatten()
        self.fixture.process(201.0, 'BUY')
        self.assertIsNotNone(self.trader._flatten_reason)
        self.assertTrue(self.fixture.manager.positions)
        self.assertNotIn('evaluated', self.fixture.events)
        self.fixture.health.price_exit_allowed = True
        self.fixture.process(201.0, 'BUY')
        self.assertFalse(self.fixture.manager.positions)
        self.assertNotIn('evaluated', self.fixture.events)
        self.assertTrue(self.trader.is_running)

    def test_buy_commit_is_blocked_by_unresolved_provider_state(self) -> None:
        self.entry()
        self.trader._execute_signal(TradingSignal(action='BUY', price=201), self.fixture.tick, self.fixture.health)
        self.trader.strategy.cancel_pending_entry.assert_called_with('EXECUTION_NOT_SETTLED')
        self.assertFalse(self.fixture.manager.positions)

    def test_buy_commit_is_blocked_by_flatten_intent(self) -> None:
        self.trader._flatten_reason = 'Manual Flatten'
        self.trader._execute_signal(TradingSignal(action='BUY'), self.fixture.tick, self.fixture.health)
        self.trader.strategy.cancel_pending_entry.assert_called_with('FLATTEN_IN_PROGRESS')

    def test_position_finalization_does_not_stop_before_provider_settles(self) -> None:
        pid = self.fixture.open(1)
        self.entry()
        self.trader._stop_after_flatten = True
        self.fixture.manager.close_position_full(pid, 201, self.now, 'Exit', self.now)
        self.trader._finalize_position_if_closed('Exit')
        self.assertIsNone(self.trader.active_position_id)
        self.assertTrue(self.trader.is_running)

    def test_stop_escalates_existing_manual_flatten_without_losing_it(self) -> None:
        self.entry()
        self.flatten()
        self.stop()
        self.assertTrue(self.trader._stop_after_flatten)
        self.assertEqual(self.trader._flatten_reason, 'Manual Flatten')
        self.assertTrue(self.trader.is_running)

    def test_recovery_acknowledgement_does_not_clear_flatten_intent(self) -> None:
        self.entry()
        self.flatten()
        self.trader._recovery_needs_operator = True
        self.trader.strategy.acknowledge_recovery = Mock()
        self.trader._process_operator_event(OperatorEngineEvent(command='ACKNOWLEDGE_RECOVERY', reason='Reviewed'))
        self.assertIsNotNone(self.trader._flatten_reason)
        self.assertTrue(self.trader.completion_blockers)

    def test_forced_cleanup_reports_unresolved_and_never_claims_clean_stop(self) -> None:
        self.entry()
        self.finalization_fixture()
        with self.assertLogs('myQuant.live.trader', level='INFO') as logs:
            self.trader._finalize_session()
        self.assertTrue(self.trader.wait_until_stopped(timeout=0))
        self.assertTrue(self.trader.completion_blockers)
        self.assertTrue(any(value.startswith('execution_unresolved:') for value in self.trader.finalization_errors))
        self.assertTrue(any('STOPPED_UNRESOLVED' in value for value in logs.output))
        self.trader.source.disconnect.assert_called_once()

    def test_stream_paper_duration_can_stop_without_another_tick(self) -> None:
        self.trader.config = {**self.trader.config, "run_profile": "STREAM_PAPER", "paper_one_hour_limit": True}
        self.trader._paper_run_deadline = 3700.0
        self.trader._last_engine_heartbeat_log_at = self.now
        with patch("myQuant.live.trader.time.monotonic", return_value=3699.99):
            self.clock(0)
        self.assertFalse(self.trader._shutdown_requested)
        with patch("myQuant.live.trader.time.monotonic", return_value=3700.0):
            self.clock(1)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.trader._shutdown_reason, "Paper Run Duration Reached")
        self.assertFalse(self.trader.completion_blockers)

    def test_stream_paper_duration_waits_for_trusted_price_to_flatten(self) -> None:
        self.trader.config = {**self.trader.config, "run_profile": "STREAM_PAPER", "paper_one_hour_limit": True}
        self.trader._paper_run_deadline = 3700.0
        position_id = self.fixture.open()
        self.fixture.health.price_exit_allowed = False
        with patch("myQuant.live.trader.time.monotonic", return_value=3700.0):
            self.clock(1)
        self.assertTrue(self.trader._shutdown_requested)
        self.assertTrue(self.trader.is_running)
        self.assertIn(position_id, self.trader.position_manager.positions)
        self.assertTrue(self.trader.completion_blockers)

        self.fixture.health.price_exit_allowed = True
        self.fixture.tick.exchange_ts = self.now + timedelta(seconds=2)
        self.trader._last_classified_tick = self.fixture.tick
        with patch("myQuant.live.trader.time.monotonic", return_value=3701.0):
            self.clock(2)
        self.assertFalse(self.trader.is_running)
        self.assertFalse(self.trader.position_manager.positions)
        self.assertFalse(self.trader.completion_blockers)

    def test_session_cutoff_precedes_due_paper_duration_even_on_backlogged_tick(self) -> None:
        self.trader.config = {
            **self.trader.config, "run_profile": "STREAM_PAPER",
            "data_source": {"kind": "BROKER_STREAM"}, "paper_one_hour_limit": True,
        }
        self.trader._paper_run_deadline = 3700.0
        cutoff = self.now.replace(hour=9, minute=40, second=0)
        self.fixture.tick.exchange_ts = cutoff - timedelta(seconds=1)
        self.fixture.tick.ingest_ts = cutoff
        with patch("myQuant.live.trader.time.monotonic", return_value=3700.0):
            self.trader._process_raw_tick({"connection_generation": 1}, "NIFTY", observed_at=cutoff)
        self.assertEqual(self.trader._shutdown_reason, "Session End")
        self.assertFalse(self.trader.is_running)
        self.assertNotIn("evaluated", self.fixture.events)

    def test_stream_paper_stop_flushes_capture_with_recovery_unresolved(self) -> None:
        self.finalization_fixture()
        self.trader.config = {**self.trader.config, 'run_profile': 'STREAM_PAPER'}
        self.trader.position_manager.risk_recovery_blocked = True
        capture = Mock()
        self.trader._paper_exit_capture = capture

        with self.assertLogs('myQuant.live.trader', level='INFO') as logs:
            self.stop()
            self.assertFalse(self.trader.is_running)
            self.trader._finalize_session()

        capture.close.assert_called_once_with(
            at=self.now, reason="Operator Stop", requested_at=self.now,
            blockers=("Paper position ownership is unresolved",),
        )
        self.trader.source.disconnect.assert_called_once_with()
        self.assertTrue(self.trader.wait_until_stopped(timeout=0))
        self.assertTrue(self.trader.position_manager.risk_recovery_blocked)
        self.assertEqual(
            self.trader.finalization_errors,
            ['execution_unresolved: Paper position ownership is unresolved'],
        )
        self.assertTrue(any('STOPPED_UNRESOLVED' in line for line in logs.output))
        self.assertFalse(any('flat and settled' in line for line in logs.output))

    def test_terminal_market_failure_finalizes_paper_on_engine_thread(self) -> None:
        self.finalization_fixture()
        self.trader.config = {**self.trader.config, 'run_profile': 'STREAM_PAPER'}
        self.trader._engine_events = SimpleQueue()
        self.trader.feed_health_monitor.record_connection_event = Mock()
        capture = self.trader._paper_exit_capture = Mock()
        broker = BrokerAdapter.__new__(BrokerAdapter)
        broker.params = self.trader.config
        broker.connection_generation = 0
        broker.connection_event_callback = self.trader._enqueue_connection_event
        broker.gui_notification_callback = Mock()
        broker.stop_session = Mock()
        failure = 'Angel One refused the market-data WebSocket (HTTP 429)'

        broker.on_ws_fatal_error(failure)
        broker.stop_session.assert_not_called()
        broker.gui_notification_callback.assert_called_once()
        self.assertTrue(self.trader.is_running)
        with patch('myQuant.live.trader.runtime_now', return_value=self.now):
            self.trader._process_engine_event(self.trader._engine_events.get_nowait())
        self.assertFalse(self.trader.is_running)
        self.trader._finalize_session()
        self.assertTrue(self.trader.wait_until_stopped(timeout=0))
        self.assertEqual(self.trader.finalization_errors, [f'market_data: {failure}'])
        capture.close.assert_called_once_with(
            at=self.now, reason="Market Data Connection Failed", requested_at=self.now, blockers=(),
        )
        self.trader.source.disconnect.assert_called_once_with()

    def test_terminal_market_failure_preserves_unpriced_paper_exposure(self) -> None:
        position_id = self.fixture.open()
        self.finalization_fixture()
        self.trader.config = {**self.trader.config, 'run_profile': 'STREAM_PAPER'}
        self.trader.feed_health_monitor.record_connection_event = Mock()
        self.fixture.health.price_exit_allowed = False

        self.trader._process_connection_event(ConnectionEngineEvent('FAILED', 2), now=self.now)
        self.assertFalse(self.trader.is_running)
        self.trader._finalize_session()

        self.assertEqual(self.trader.active_position_id, position_id)
        self.assertIn(position_id, self.trader.position_manager.positions)
        self.assertEqual(self.fixture.exits(), [])
        self.assertTrue(any(error.startswith('execution_unresolved:')
                            for error in self.trader.finalization_errors))
        self.trader.source.disconnect.assert_called_once_with()

    def test_stream_paper_recovery_blocker_does_not_bypass_working_order(self) -> None:
        self.trader.config = {**self.trader.config, 'run_profile': 'STREAM_PAPER'}
        self.trader.position_manager.risk_recovery_blocked = True
        self.entry()

        self.stop()

        self.assertTrue(self.trader.is_running)
        self.assertIn('Paper position ownership is unresolved', self.trader.completion_blockers)
        self.assertGreater(len(self.trader.completion_blockers), 1)

    def test_settled_cleanup_still_finishes_exactly_once(self) -> None:
        self.finalization_fixture()
        self.trader._finalize_session()
        self.trader._finalize_session()
        self.assertEqual(self.trader.completion_blockers, ())
        self.assertEqual(self.trader.finalization_errors, [])
        self.trader.source.disconnect.assert_called_once()


if __name__ == '__main__':
    unittest.main()
