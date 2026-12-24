from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import pytz

import myQuant.live.broker_adapter as broker_adapter_module
from myQuant.live.data_simulator import DataSimulator
from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.utils.clock import configure_market_timezone


class DataSimulatorIngestionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")

    def _write_csv(self, directory: str, filename: str, content: str) -> str:
        path = Path(directory) / filename
        path.write_text(content, encoding="utf-8")
        return str(path)

    def test_epoch_milliseconds_without_symbol_column_are_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "livePrice_NIFTY11AUG2624400CE_20260807_1530.csv",
                "# panther_tick_format=2\n"
                "# symbol=NIFTY11AUG2624400CE\n"
                "# price_unit=INR\n"
                "# source_price_unit=PAISE\n"
                "timestamp,price,volume\n"
                "1.78608554E+12,231.50,8639475\n"
                "1786085541000,231.65,8639475\n",
            )
            simulator = DataSimulator(path, expected_symbol="DataFile")
            simulator.tick_delay = 0

            self.assertTrue(simulator.load_data(), simulator.load_error)
            self.assertIsNotNone(simulator.data)
            assert simulator.data is not None
            self.assertNotIn("symbol", simulator.data.columns)
            tick = simulator.get_next_tick()

            self.assertIsNotNone(tick)
            assert tick is not None
            self.assertEqual(tick["symbol"], "NIFTY11AUG2624400CE")
            self.assertEqual(
                tick["timestamp"],
                pytz.timezone("Asia/Kolkata").localize(
                    datetime(2026, 8, 7, 12, 22, 20)
                ),
            )
            self.assertEqual(simulator.timestamp_format_counts["epoch_ms"], 2)
            self.assertEqual(simulator.file_metadata["price_unit"], "INR")

    def test_broker_price_round_trip_converts_paise_once(self) -> None:
        normalized = BrokerAdapter.normalize_broker_price(23150)

        self.assertEqual(normalized, 231.50)
        self.assertEqual(round(normalized * 100), 23150)

    def test_tick_capture_failure_is_nonfatal_and_recorded(self) -> None:
        adapter = object.__new__(BrokerAdapter)
        adapter._initialize_tick_capture_state()
        adapter.tick_logging_enabled = True
        adapter.tick_writer = Mock()
        adapter.tick_writer.writerow.side_effect = OSError("disk full")

        adapter._log_tick_to_csv(
            {
                "exchange_timestamp": "2026-08-07 09:15:00+05:30",
                "raw_price": 23150,
                "raw_volume": 100,
            },
            "NIFTY11AUG2624400CE",
        )

        status = adapter.get_tick_capture_status()
        self.assertFalse(status["complete"])
        self.assertEqual(status["attempted"], 1)
        self.assertEqual(status["written"], 0)
        self.assertEqual(status["failures"], 1)
        self.assertIn("disk full", status["last_error"])

    def test_broker_tick_log_displays_normalized_rupees(self) -> None:
        adapter = object.__new__(BrokerAdapter)
        adapter._connection_subscribed = True
        adapter.connection_generation = 1
        adapter.no_tick_count = 0
        adapter.stale_warning_sent = False
        adapter.feed_frozen_warning_sent = False
        adapter._broker_tick_count = 0
        adapter.on_tick_callback = Mock()
        adapter._log_tick_to_csv = Mock()

        # This test calls the adapter directly. Supply the WebSocket timing
        # context locally instead of inheriting a prior replay's global state.
        from myQuant.utils.performance_metrics import PreConvergenceInstrumentor
        metrics = PreConvergenceInstrumentor()
        metrics.start_websocket_tick()
        with patch.object(broker_adapter_module, "_pre_convergence_instrumentor", metrics), \
             patch.object(broker_adapter_module.logger, "info") as log_info:
            adapter._handle_websocket_tick(
                {
                    "exchange_timestamp": "2026-08-07 09:15:00+05:30",
                    "raw_price": 23150,
                    "raw_volume": 100,
                },
                "NIFTY11AUG2624400CE",
            )

        messages = "\n".join(
            str(call.args[0]) for call in log_info.call_args_list
        )
        self.assertIn("price: ₹231.50", messages)
        self.assertNotIn("price: ₹23150", messages)

    def test_recorded_csv_round_trip_is_canonical_rupees(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            original_log_dir = broker_adapter_module.TICK_LOG_DIR
            broker_adapter_module.TICK_LOG_DIR = Path(directory)
            try:
                adapter = object.__new__(BrokerAdapter)
                adapter.symbol = "NIFTY11AUG2624400CE"
                runtime_start = pytz.timezone("Asia/Kolkata").localize(
                    datetime(2026, 8, 7, 9, 15)
                )
                adapter._init_tick_logging(
                    {"session": {"end_hour": 15, "end_min": 30}},
                    runtime_start,
                )
                adapter._log_tick_to_csv(
                    {
                        "exchange_timestamp": "2026-08-07 09:15:00+05:30",
                        "raw_price": 23150,
                        "raw_volume": 100,
                    },
                    adapter.symbol,
                )
                output_path = (
                    Path(directory)
                    / "livePrice_NIFTY11AUG2624400CE_20260807_1530.csv"
                )
                adapter._close_tick_logging()

                text = output_path.read_text(encoding="utf-8")
                self.assertIn("# price_unit=INR", text)
                self.assertIn("timestamp,price,volume", text)
                self.assertIn("231.5", text)
                self.assertNotIn("23150,100", text)

                simulator = DataSimulator(
                    str(output_path),
                    expected_symbol="DataFile",
                )
                simulator.tick_delay = 0
                self.assertTrue(simulator.load_data(), simulator.load_error)
                tick = simulator.get_next_tick()
                self.assertIsNotNone(tick)
                assert tick is not None
                self.assertEqual(tick["price"], 231.5)
            finally:
                broker_adapter_module.TICK_LOG_DIR = original_log_dir

    def test_untagged_raw_paise_file_fails_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "livePrice_NIFTY11AUG2624400CE_20260807_1530.csv",
                "timestamp,price,volume\n"
                "1786085540000,23150,1\n",
            )
            simulator = DataSimulator(path, expected_symbol="DataFile")

            self.assertFalse(simulator.load_data())
            self.assertIn("resemble raw broker paise", simulator.load_error or "")

    def test_iso_timestamp_and_blank_symbol_column_remain_supported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "1411P.csv",
                "timestamp,price,volume,symbol\n"
                "2025-11-14 09:09:34.829787+05:30,131.05,0,\n"
                "2025-11-14 09:09:55.931929+05:30,131.05,0,\n",
            )
            simulator = DataSimulator(path, expected_symbol="DataFile")
            simulator.tick_delay = 0

            self.assertTrue(simulator.load_data(), simulator.load_error)
            tick = simulator.get_next_tick()

            self.assertIsNotNone(tick)
            assert tick is not None
            self.assertEqual(tick["symbol"], "")
            self.assertEqual(
                tick["timestamp"].isoformat(),
                "2025-11-14T09:09:34.829787+05:30",
            )
            self.assertEqual(simulator.timestamp_format_counts["datetime"], 2)

    def test_configured_symbol_mismatch_fails_at_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "livePrice_BANKNIFTY_20260807_1530.csv",
                "timestamp,price,volume\n"
                "1786085540000,23150,1\n",
            )
            simulator = DataSimulator(path, expected_symbol="NIFTY11AUG2624400CE")

            self.assertFalse(simulator.load_data())
            self.assertIn("does not match configured instrument", simulator.load_error or "")

    def test_multiple_symbols_fail_at_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "mixed.csv",
                "timestamp,price,volume,symbol\n"
                "2025-11-14 09:09:34+05:30,131.05,0,NIFTY\n"
                "2025-11-14 09:09:35+05:30,131.05,0,BANKNIFTY\n",
            )
            simulator = DataSimulator(path, expected_symbol="DataFile")

            self.assertFalse(simulator.load_data())
            self.assertIn("multiple symbols", simulator.load_error or "")

    def test_invalid_timestamp_fails_at_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_csv(
                directory,
                "bad.csv",
                "timestamp,price,volume\n"
                "not-a-timestamp,131.05,0\n",
            )
            simulator = DataSimulator(path, expected_symbol="DataFile")

            self.assertFalse(simulator.load_data())
            self.assertIn("Invalid timestamp", simulator.load_error or "")


if __name__ == "__main__":
    unittest.main()
