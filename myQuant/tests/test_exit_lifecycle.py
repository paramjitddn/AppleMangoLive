from collections import defaultdict
from datetime import datetime, time
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import pytz

from myQuant.core.liveStrategy import ModularIntradayStrategy
from myQuant.live.server_runner import UnifiedForwardTestRunner
from myQuant.live.trader import LiveTrader, OperatorEngineEvent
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

    def test_cutoff_is_inclusive(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
        trader.strategy = FakeSessionStrategy()

        self.assertIsNone(
            trader._get_session_exit_detail(aware_at(15, 9, 59))
        )
        self.assertEqual(
            trader._get_session_exit_detail(aware_at(15, 10)),
            "Session end buffer reached",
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

    def test_shutdown_waits_for_trusted_price_then_stops(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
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
            positions={"position-1": object()}
        )
        trader.is_running = True

        close_results = iter((False, True))

        def close_position(*args, **kwargs):
            closed = next(close_results)
            if closed:
                trader.active_position_id = None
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
        trader = LiveTrader.__new__(LiveTrader)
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

    def test_stop_command_preserves_the_requested_reason(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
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
