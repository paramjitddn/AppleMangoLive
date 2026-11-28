from collections import defaultdict
from datetime import date, datetime, time
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import pytz

from myQuant.core.events import EntryDecision
from myQuant.core.liveStrategy import ModularIntradayStrategy
from myQuant.core.position_manager import Position, PositionManager
from myQuant.live.server_runner import UnifiedForwardTestRunner
from myQuant.live.trader import LiveTrader, OperatorEngineEvent
from myQuant.live.paper_executor import PaperExecutor
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults
from myQuant.utils.clock import configure_market_timezone


IST = pytz.timezone("Asia/Kolkata")


def aware_at(hour: int, minute: int, second: int = 0) -> datetime:
    return IST.localize(datetime(2026, 8, 7, hour, minute, second))


class FakeSessionStrategy:
    def get_effective_session_times(self):
        return time(9, 1), time(15, 10)

    def should_exit_for_session(self, at):
        if at.time() >= time(15, 10):
            return True, "Session end buffer reached"
        return False, ""


class FakeExporter:
    def __init__(self) -> None:
        self.finalize_calls = []
        self.export_calls = 0

    def finalize(self, end_time) -> None:
        self.finalize_calls.append(end_time)

    def export_to_excel(self) -> str:
        self.export_calls += 1
        return "C:/results/session.xlsx"


class ExitLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")

    def trader_fixture(self):
        trader = LiveTrader.__new__(LiveTrader)
        trader.config = create_config_from_defaults(RunProfile.FILE_PAPER)
        trader.executor = PaperExecutor(trader.config)
        trader.position_manager = SimpleNamespace(positions={}, risk_recovery_blocked=False)
        trader.strategy = SimpleNamespace(cancel_pending_entry=Mock())
        trader._flatten_reason = None
        trader._flatten_cancel_attempted = set()
        trader.completion_blockers = ()
        trader._engine_thread_id = threading.get_ident()
        trader._last_runtime_now = None
        trader.last_processed_time = None
        trader._run_start_time = None
        trader._shutdown_trigger_time = None
        trader._shutdown_requested = False
        trader._stop_after_flatten = False
        return trader

    def test_cutoff_is_inclusive(self) -> None:
        trader = self.trader_fixture()
        trader.strategy = FakeSessionStrategy()

        self.assertIsNone(
            trader._get_session_exit_detail(aware_at(15, 9, 59))
        )
        self.assertEqual(
            trader._get_session_exit_detail(aware_at(15, 10)),
            "Session end buffer reached",
        )

    def test_tp1_ratchet_moves_remaining_risk_to_breakeven(self) -> None:
        manager = PositionManager.__new__(PositionManager)
        manager.asl_ratchet_enabled = True
        manager.asl_tp1_risk_reduction_pct = 100.0
        manager.asl_tp2_breakeven_buffer = 0.5
        manager.positions = {}

        position = Position(
            position_id="tp1-ratchet-test",
            symbol="TEST",
            entry_time=aware_at(10, 0),
            entry_price=100.0,
            initial_quantity=10,
            current_quantity=5,
            lot_size=1,
            tick_size=0.05,
            stop_loss_price=88.0,
            tp_levels=[102.0, 105.0],
            tp_percentages=[0.5, 0.5],
            tp_executed=[False, False],
        )

        manager._commit_take_profit_state(
            position=position,
            tp_index=0,
            timestamp=aware_at(10, 1),
            exit_quantity=5,
            quantity_before_close=10,
            checkpoint_time=aware_at(10, 1),
        )

        self.assertTrue(position.tp_executed[0])
        self.assertEqual(position.stop_loss_price, 100.0)

    def test_cts1_density_reduces_next_authorized_entry_size(self) -> None:
        strategy = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
        strategy.bsl_precursor_sizing_enabled = True
        strategy.current_bsl_size_keep_pct = 50.0
        strategy.current_bsl_intervention_level = 1
        strategy.current_bsl_trigger_reason = "CTS1_DENSITY_WARNING"
        decision = EntryDecision(
            allowed=True,
            lots=6,
            bsl_points=12.0,
            state="STANDARD",
            reason="ENTRY_ALLOWED",
            telemetry={"entry_decision_id": "size-down-test"},
            size_scalar=1.0,
        )

        reduced = strategy._apply_bsl_precursor_sizing_to_decision(decision)

        self.assertEqual(reduced.lots, 3)
        self.assertEqual(reduced.state, "SIZE_DOWN")
        self.assertEqual(reduced.size_scalar, 0.5)
        self.assertEqual(
            reduced.telemetry["bsl_precursor_trigger_reason"],
            "CTS1_DENSITY_WARNING",
        )

    def test_strategy_rejects_entry_at_exact_cutoff(self) -> None:
        strategy = SimpleNamespace(
            entry_pause_reason=None,
            is_within_trade_block=Mock(return_value=(False, "")),
            is_trading_session=Mock(return_value=True),
            get_effective_session_times=Mock(
                return_value=(time(9, 1), time(15, 10))
            ),
            daily_stats={"trades_today": 0},
            max_positions_per_day=10,
            _check_consecutive_green_ticks=Mock(return_value=True),
            session_loss_limit_enabled=False,
            _pre_signal_audit=defaultdict(int),
            signal_generator=SimpleNamespace(prev_tick_price=None),
            perf_logger=SimpleNamespace(entry_blocked=Mock()),
            current_green_tick_threshold=3,
            get_green_bars_count=Mock(return_value=3),
        )
        health = SimpleNamespace(
            entry_allowed=True,
            entry_streak_ready=True,
            entry_reason="",
            consecutive_healthy_ticks=10,
            required_healthy_ticks=10,
        )

        allowed = ModularIntradayStrategy.can_enter_new_position(
            strategy,
            aware_at(15, 10),
            240.0,
            health,
        )

        self.assertFalse(allowed)
        strategy.perf_logger.entry_blocked.assert_called_once()
        self.assertIn(
            "At or after buffer end",
            strategy.perf_logger.entry_blocked.call_args.args[0],
        )

    def test_session_end_skips_regime_persistence_when_disabled(self) -> None:
        strategy = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
        strategy.log_entry_funnel = Mock()
        strategy.regime_enabled = False
        strategy.position_entry_decision_id = "decision-1"
        strategy.vr_tracker = Mock()
        strategy.regime_storage = Mock()

        strategy.on_session_end(aware_at(15, 10))

        self.assertIsNone(strategy.position_entry_decision_id)
        strategy.vr_tracker.save_for_next_session.assert_not_called()
        strategy.regime_storage.save_session_data.assert_not_called()

    def test_session_end_propagates_regime_persistence_failure(self) -> None:
        strategy = ModularIntradayStrategy.__new__(ModularIntradayStrategy)
        strategy.log_entry_funnel = Mock()
        strategy.regime_enabled = True
        strategy.position_entry_decision_id = None
        strategy.session_date = date(2026, 8, 7)
        strategy.vr_use_previous_session = False
        strategy.current_regime = "TRENDING"
        strategy.vr_tracker = SimpleNamespace(
            save_for_next_session=Mock(return_value=[1.0, 2.0]),
            calculate_vr=Mock(return_value=1.5),
        )
        strategy.regime_storage = SimpleNamespace(
            save_session_data=Mock(side_effect=OSError("storage unavailable"))
        )

        with self.assertRaisesRegex(OSError, "storage unavailable"):
            strategy.on_session_end(aware_at(15, 10))

    def test_shutdown_waits_for_trusted_price_then_stops(self) -> None:
        trader = self.trader_fixture()
        trader.config = {
            "run_profile": "STREAM_PAPER",
        }
        trader._shutdown_requested = False
        trader._shutdown_reason = ""
        trader._shutdown_detail = ""
        trader._shutdown_trigger_time = None
        trader._stop_after_flatten = False
        trader.active_position_id = "position-1"
        trader.position_manager = SimpleNamespace(
            positions={"position-1": object()}, risk_recovery_blocked=False
        )
        trader.is_running = True

        close_results = iter((False, True))

        def close_position(*args, **kwargs):
            closed = next(close_results)
            if closed:
                trader.active_position_id = None
                trader.position_manager.positions.clear()
            return closed

        trader.close_position = Mock(side_effect=close_position)

        trader._begin_graceful_shutdown(
            reason="Manual Paper Session Exit",
            trigger_time=aware_at(14, 0),
            detail="Operator or lifecycle stop request",
        )
        self.assertTrue(trader.is_running)

        trader._progress_graceful_shutdown()
        self.assertFalse(trader.is_running)
        self.assertEqual(trader.close_position.call_count, 2)

    def test_finalization_exports_exactly_once(self) -> None:
        trader = self.trader_fixture()
        exporter = FakeExporter()
        source = SimpleNamespace(disconnect=Mock())
        strategy = SimpleNamespace(
            on_session_end=Mock(),
            log_entry_source_audit=Mock(),
        )
        end_time = aware_at(15, 10)

        trader._finalization_started = False
        trader.is_running = True
        trader.last_processed_time = end_time
        trader._last_runtime_now = None
        trader._shutdown_trigger_time = end_time
        trader._run_start_time = aware_at(9, 1)
        trader._shutdown_reason = "Session End"
        trader.active_position_id = None
        trader.source = source
        trader.strategy = strategy
        trader.finalization_errors = []
        trader.results_exporter = exporter
        trader.skip_excel_export = False
        trader.last_export_path = None
        trader._shutdown_complete = threading.Event()
        trader.flush_entry_telemetry = Mock()
        trader._generate_performance_report = Mock()
        trader._log_export_trade_summary = Mock()

        trader._finalize_session()
        trader._finalize_session()

        source.disconnect.assert_called_once_with()
        strategy.on_session_end.assert_called_once_with(end_time)
        self.assertEqual(exporter.finalize_calls, [end_time])
        self.assertEqual(exporter.export_calls, 1)
        self.assertEqual(
            trader.last_export_path,
            "C:/results/session.xlsx",
        )
        self.assertTrue(trader.wait_until_stopped(timeout=0))

    def test_finalization_records_strategy_session_end_failure(self) -> None:
        trader = self.trader_fixture()
        end_time = aware_at(15, 10)
        trader._finalization_started = False
        trader.is_running = True
        trader.last_processed_time = end_time
        trader._last_runtime_now = None
        trader._shutdown_trigger_time = end_time
        trader._run_start_time = aware_at(9, 1)
        trader._shutdown_reason = "Session End"
        trader.active_position_id = None
        trader.source = SimpleNamespace(disconnect=Mock())
        trader.strategy = SimpleNamespace(
            on_session_end=Mock(side_effect=OSError("regime storage unavailable")),
            log_entry_source_audit=Mock(),
        )
        trader.finalization_errors = []
        trader.results_exporter = FakeExporter()
        trader.skip_excel_export = False
        trader.last_export_path = None
        trader._shutdown_complete = threading.Event()
        trader.flush_entry_telemetry = Mock()
        trader._generate_performance_report = Mock()
        trader._log_export_trade_summary = Mock()

        trader._finalize_session()

        self.assertIn(
            "strategy_session_end: regime storage unavailable",
            trader.finalization_errors,
        )

    def test_finalization_records_incomplete_tick_capture(self) -> None:
        trader = self.trader_fixture()
        end_time = aware_at(15, 10)
        trader._finalization_started = False
        trader.is_running = True
        trader.last_processed_time = end_time
        trader._last_runtime_now = None
        trader._shutdown_trigger_time = end_time
        trader._run_start_time = aware_at(9, 1)
        trader._shutdown_reason = "Session End"
        trader.active_position_id = None
        trader.source = SimpleNamespace(
            disconnect=Mock(),
            get_tick_capture_status=Mock(
                return_value={
                    "complete": False,
                    "attempted": 100,
                    "written": 99,
                    "failures": 1,
                    "last_error": "write: OSError: disk full",
                }
            ),
        )
        trader.strategy = SimpleNamespace(
            on_session_end=Mock(),
            log_entry_source_audit=Mock(),
        )
        trader.finalization_errors = []
        trader.results_exporter = FakeExporter()
        trader.skip_excel_export = False
        trader.last_export_path = None
        trader._shutdown_complete = threading.Event()
        trader.flush_entry_telemetry = Mock()
        trader._generate_performance_report = Mock()
        trader._log_export_trade_summary = Mock()

        with self.assertLogs("myQuant.live.trader", level="INFO") as logs:
            trader._finalize_session()

        self.assertTrue(
            any(
                error.startswith("tick_capture: incomplete")
                for error in trader.finalization_errors
            )
        )
        self.assertTrue(
            any("finalization COMPLETED_WITH_ERRORS" in line for line in logs.output)
        )

    def test_stop_command_preserves_the_requested_reason(self) -> None:
        trader = self.trader_fixture()
        trader.is_running = True
        trader._shutdown_complete = threading.Event()
        trader._engine_events = queue.SimpleQueue()

        self.assertTrue(trader.stop(reason="Cloud Service Shutdown"))
        event = trader._engine_events.get_nowait()

        self.assertIsInstance(event, OperatorEngineEvent)
        self.assertEqual(event.command, "STOP")
        self.assertEqual(event.reason, "Cloud Service Shutdown")

    def test_headless_runner_propagates_stop_reason(self) -> None:
        runner = UnifiedForwardTestRunner.__new__(UnifiedForwardTestRunner)
        runner.trader = SimpleNamespace(stop=Mock(return_value=True))

        self.assertTrue(runner.stop(reason="Cloud API Session Exit"))
        runner.trader.stop.assert_called_once_with(
            reason="Cloud API Session Exit"
        )


if __name__ == "__main__":
    unittest.main()
