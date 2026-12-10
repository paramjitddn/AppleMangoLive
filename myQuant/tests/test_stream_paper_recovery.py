from datetime import datetime
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch

import pytz

from myQuant.core.position_manager import Position, PositionManager, PositionStatus
from myQuant.live.trader import LiveTrader, OperatorEngineEvent
from myQuant.utils.clock import configure_market_timezone


IST = pytz.timezone("Asia/Kolkata")


def aware_at(hour: int, minute: int) -> datetime:
    return IST.localize(datetime(2026, 8, 7, hour, minute))


def checkpoint_manager(path: Path, profile: str = "STREAM_PAPER") -> PositionManager:
    """Create the small PositionManager surface needed for checkpoint tests."""
    manager = PositionManager.__new__(PositionManager)
    manager.shadow_mode = False
    manager.config = {"run_profile": profile}
    manager.config_hash = "test-config-hash"
    manager.positions = {}
    manager.completed_trades = []
    manager.daily_pnl = 0.0
    manager.reserved_capital = 0.0
    manager.recovery_outcome = None
    manager._get_checkpoint_path = Mock(return_value=path)
    manager._log_checkpoint_path = Mock()
    manager.rollover_to_trading_date = Mock()
    return manager


class StreamPaperRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")

    def test_stale_empty_checkpoint_is_ignored_before_schema_validation(self) -> None:
        reader = checkpoint_manager(Path("state_checkpoint.json"))
        reader._get_checkpoint_path = Mock(
            return_value=SimpleNamespace(exists=Mock(return_value=True))
        )
        legacy_empty_checkpoint = {
            "schema_version": 1,
            "run_profile": "FILE_PAPER",
            "timestamp": "2026-08-07T16:00:00",
            "positions": {},
        }

        with patch(
            "builtins.open",
            mock_open(read_data=json.dumps(legacy_empty_checkpoint)),
        ):
            outcome = reader.initialize_recovery(
                IST.localize(datetime(2026, 8, 11, 9, 1))
            )

        self.assertFalse(outcome.needs_operator)
        self.assertEqual(outcome.recovered_position_ids, ())
        self.assertIsNone(outcome.reason)

    def test_empty_checkpoint_from_other_profile_is_ignored(self) -> None:
        reader = checkpoint_manager(Path("state_checkpoint.json"))
        reader._get_checkpoint_path = Mock(
            return_value=SimpleNamespace(exists=Mock(return_value=True))
        )
        unrelated_checkpoint = {
            "run_profile": "FILE_PAPER",
            "timestamp": IST.localize(
                datetime(2026, 8, 11, 8, 55)
            ).isoformat(),
            "positions": {},
        }

        with patch(
            "builtins.open",
            mock_open(read_data=json.dumps(unrelated_checkpoint)),
        ):
            outcome = reader.initialize_recovery(
                IST.localize(datetime(2026, 8, 11, 9, 1))
            )

        self.assertFalse(outcome.needs_operator)
        self.assertEqual(outcome.recovered_position_ids, ())
        self.assertIsNone(outcome.reason)

    def test_current_day_empty_checkpoint_still_requires_schema_review(self) -> None:
        reader = checkpoint_manager(Path("state_checkpoint.json"))
        reader._get_checkpoint_path = Mock(
            return_value=SimpleNamespace(exists=Mock(return_value=True))
        )
        current_day_checkpoint = {
            "schema_version": 1,
            "run_profile": "STREAM_PAPER",
            "timestamp": IST.localize(datetime(2026, 8, 11, 8, 55)).isoformat(),
            "positions": {},
        }

        with patch(
            "builtins.open",
            mock_open(read_data=json.dumps(current_day_checkpoint)),
        ):
            outcome = reader.initialize_recovery(
                IST.localize(datetime(2026, 8, 11, 9, 1))
            )

        self.assertTrue(outcome.needs_operator)
        self.assertEqual(outcome.reason, "CHECKPOINT_SCHEMA_MISMATCH")

    def test_stale_checkpoint_with_positions_still_requires_review(self) -> None:
        reader = checkpoint_manager(Path("state_checkpoint.json"))
        reader._get_checkpoint_path = Mock(
            return_value=SimpleNamespace(exists=Mock(return_value=True))
        )
        checkpoint_with_position = {
            "schema_version": 1,
            "run_profile": "FILE_PAPER",
            "timestamp": "2026-08-07T16:00:00",
            "positions": {"position-1": {"status": "OPEN"}},
        }

        with patch(
            "builtins.open",
            mock_open(read_data=json.dumps(checkpoint_with_position)),
        ):
            outcome = reader.initialize_recovery(
                IST.localize(datetime(2026, 8, 11, 9, 1))
            )

        self.assertTrue(outcome.needs_operator)
        self.assertEqual(outcome.reason, "CHECKPOINT_SCHEMA_MISMATCH")

    def test_stream_paper_checkpoint_round_trip_requires_acknowledgement(self) -> None:
        checkpoint_path = Path("state_checkpoint.json")
        writer = checkpoint_manager(checkpoint_path)
        writer.daily_pnl = 123.45
        writer.reserved_capital = 500.0
        writer.positions = {
            "position-1": Position(
                position_id="position-1",
                symbol="NIFTY11AUG2624400CE",
                entry_time=aware_at(10, 0),
                entry_price=231.5,
                initial_quantity=75,
                current_quantity=75,
                lot_size=75,
                tick_size=0.05,
                status=PositionStatus.OPEN,
            )
        }
        with patch("builtins.open", mock_open()) as open_mock, patch(
            "myQuant.core.position_manager.os.fsync"
        ), patch("myQuant.core.position_manager.os.replace"):
            file_handle = open_mock.return_value.__enter__.return_value
            writer._save_checkpoint(aware_at(10, 5))
            saved_state = json.loads(
                "".join(call.args[0] for call in file_handle.write.call_args_list)
            )

        reader = checkpoint_manager(checkpoint_path)
        reader._get_checkpoint_path = Mock(
            return_value=SimpleNamespace(exists=Mock(return_value=True))
        )
        with patch(
            "builtins.open",
            mock_open(read_data=json.dumps(saved_state)),
        ):
            outcome = reader.initialize_recovery(aware_at(10, 6))

        self.assertEqual(outcome.recovered_position_ids, ("position-1",))
        self.assertTrue(outcome.needs_operator)
        self.assertEqual(outcome.reason, "RECOVERED_OPEN_POSITION")
        self.assertEqual(reader.daily_pnl, 123.45)
        self.assertEqual(reader.positions["position-1"].status, PositionStatus.OPEN)

    def test_file_paper_does_not_create_streaming_checkpoint(self) -> None:
        manager = checkpoint_manager(
            Path("state_checkpoint.json"),
            profile="FILE_PAPER",
        )
        with patch("builtins.open", mock_open()) as open_mock:
            manager._save_checkpoint(aware_at(10, 5))

        open_mock.assert_not_called()

    def test_stream_paper_start_uses_recovery_without_live_broker_binding(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
        recovery = SimpleNamespace(recovered_position_ids=(), needs_operator=False)
        trader.config = {
            "run_profile": "STREAM_PAPER",
            "data_source": {"kind": "BROKER_STREAM"},
            "strategy": {
                "nan_streak_threshold": 3,
                "nan_recovery_threshold": 2,
            },
        }
        trader.executor = SimpleNamespace(preflight=Mock())
        trader.position_manager = SimpleNamespace(
            initialize_recovery=Mock(return_value=recovery)
        )
        trader._reconcile_recovery = Mock()
        trader.source = SimpleNamespace(
            on_tick_callback=None,
            on_connection_event=None,
            connect=Mock(),
        )
        trader.capital = SimpleNamespace(bind_connection=Mock())
        trader._shutdown_complete = threading.Event()
        trader.finalization_errors = []
        trader.skip_excel_export = True
        trader._run_engine_loop = Mock()
        trader._finalize_session = Mock()

        trader.config["paper_one_hour_limit"] = True
        with patch("myQuant.live.trader.runtime_now", return_value=aware_at(9, 1)), patch(
            "myQuant.live.trader.time.monotonic", return_value=10.0,
        ):
            trader.start()

        self.assertEqual(trader._paper_run_deadline, 3610.0)
        trader.position_manager.initialize_recovery.assert_called_once_with(aware_at(9, 1))
        trader._reconcile_recovery.assert_called_once_with(recovery)
        trader.capital.bind_connection.assert_not_called()

    def test_recovered_stream_paper_position_stays_paused_until_acknowledged(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
        trader._recovery_needs_operator = True
        trader.strategy = SimpleNamespace(acknowledge_recovery=Mock())

        trader._process_operator_event(
            OperatorEngineEvent(
                command="ACKNOWLEDGE_RECOVERY",
                reason="operator reviewed recovered paper position",
            )
        )

        self.assertFalse(trader._recovery_needs_operator)
        trader.strategy.acknowledge_recovery.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
