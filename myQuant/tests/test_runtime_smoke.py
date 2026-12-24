from types import MappingProxyType, SimpleNamespace
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from myQuant.main import (
    app,
    get_status,
    normalize_cloud_runtime_paths,
    summarize_strategy_position,
)
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.utils.contract_snapshot import CONTRACT_SNAPSHOT_SCHEMA
from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.live.broker_order_updates import BrokerOrderUpdates
from myQuant.live.feed_health_monitor import FeedHealthMonitor
from myQuant.live.profiles.stream_live import BrokerAvailableCapital, build_executor
from myQuant.live.runtime_composition import (
    PRODUCTION_FACTORIES,
    build_runtime_components,
)
from myQuant.live.trader import BrokerAccountStatus, LiveTrader
from myQuant.utils.config_helper import (
    RunProfile,
    config_to_json_dict,
    create_config_from_defaults,
    validate_and_freeze_config,
)


def add_contract_snapshot(config: dict) -> dict:
    instrument = config["instrument"]
    instrument["token"] = "99926000"
    instrument["instrument_type"] = "NIFTY"
    instrument["contract_snapshot"] = {
        "schema_version": CONTRACT_SNAPSHOT_SCHEMA,
        "symbol": instrument["symbol"],
        "token": instrument["token"],
        "exchange": instrument["exchange"],
        "lot_size": 65,
        "tick_size": 0.05,
        "instrument_type": "OPTIDX",
        "expiry": None,
        "master_as_of": datetime.now(timezone.utc).isoformat(),
        "source_row_sha256": "a" * 64,
    }
    return config


class BrokerAccountReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.at = datetime(2026, 11, 5, 5, 0, tzinfo=timezone.utc)
        self.position = {"tradingsymbol": "NIFTY10NOV2624000CE", "symboltoken": "12345",
                         "exchange": "NFO", "producttype": "INTRADAY", "netqty": "65"}
        self.connection = Mock(spec=["position", "orderBook", "tradeBook", "rmsLimit"])
        self.connection.tradeBook.return_value = {"status": True, "data": []}
        self.connection.position.return_value = {"status": True, "data": [self.position]}
        self.connection.orderBook.return_value = {"status": True, "data": []}
        self.connection.rmsLimit.return_value = {"status": True, "data": {"availablecash": "28000.01"}}
        adapter = BrokerAdapter.__new__(BrokerAdapter)
        adapter.connection = self.connection
        adapter.credentials = {"client_code": "OFFLINE-ACCOUNT"}
        trader = LiveTrader.__new__(LiveTrader)
        trader.config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        # Match the live GUI. F3.2 reporting is enabled only on paper profiles.
        trader.config["risk"]["zone_sizing"]["f32_observation"]["enabled"] = False
        trader.capital = BrokerAvailableCapital(trader.config)
        trader.capital.bind_connection(self.connection)
        trader.feed_health_monitor = FeedHealthMonitor(trader.config)
        trader.position_manager = SimpleNamespace(
            positions={"stale": SimpleNamespace(symbol=self.position["tradingsymbol"], current_quantity=130)},
        )
        trader._broker_state = BrokerAccountStatus()
        trader._flatten_reason = None
        self.adapter = adapter
        self.read_at = self.at
        self.events = []
        self.account_updates = BrokerOrderUpdates(
            account_id="OFFLINE-ACCOUNT", api_key="mock",
            session_info={"jwt_token": "mock-token", "feed_token": "mock-feed"},
            read_account=adapter.fetch_account_state, read_capital=trader.capital.refresh,
            callback=self.events.append, clock=lambda: self.read_at,
        )
        self.account_updates._invalidate("BROKER_ACCOUNT_REFRESH_PENDING", connected=True)
        trader.source = SimpleNamespace(
            broker_updates_active=True, request_account_refresh=self.account_updates.request_refresh,
            is_broker_account_current=self.account_updates.is_current,
            is_broker_connection_current=self.account_updates.is_connection_current,
        )
        self.trader = trader

    def refresh(self, at: datetime) -> None:
        self.read_at = at
        self.trader._refresh_live_account_health(at, force_reconciliation=True)
        self.account_updates._read_once()
        self.account_updates._read_capital_once()
        for event in self.events:
            self.trader._process_broker_update(event, at)
        self.events.clear()

    def test_broker_quantity_and_funds_override_stale_local_quantity(self) -> None:
        self.refresh(self.at)
        status = self.trader.broker_account_status(self.at)
        view = status.observation
        self.assertIsNone(status.execution_view)
        self.assertEqual(view.account_id, "OFFLINE-ACCOUNT")
        self.assertEqual(view.positions[0].net_quantity, 65)
        self.assertEqual(view.positions[0].token, "12345")
        self.assertEqual(self.trader.capital.refresh(self.at).available_capital, Decimal("28000.01"))
        self.assertEqual(self.trader._completion_blockers(self.at), (
            "Broker reports open exposure", "Broker trades and intraday positions need reconciliation",
        ))
        self.assertEqual(self.trader.position_manager.positions["stale"].current_quantity, 130)
        self.assertEqual([call[0] for call in self.connection.mock_calls],
                         ["orderBook", "position", "tradeBook", "rmsLimit"])

    def test_inactive_worker_never_reads_accounts_or_reuses_verified_state(self) -> None:
        self.connection.position.return_value = {"status": True, "data": []}
        self.refresh(self.at)
        verified = self.trader.broker_account_view(self.at)
        self.assertIsNotNone(verified)
        self.connection.reset_mock()
        self.trader.source = self.adapter
        self.trader._refresh_live_account_health(self.at, force_reconciliation=True)
        status = self.trader.broker_account_status(self.at)
        self.assertIsNone(status.execution_view)
        self.assertIs(status.last_verified, verified)
        self.assertFalse(self.trader.feed_health_monitor.get_snapshot().reconciliation_trusted)
        self.assertEqual(self.connection.mock_calls, [])

    def test_open_orders_occupy_slot_even_with_zero_broker_position(self) -> None:
        self.connection.position.return_value = {"status": True, "data": []}
        self.connection.rmsLimit.return_value = {"status": True, "data": {"availablecash": "0"}}
        order = {"orderid": 42, "status": "open", "orderstatus": "open", "symboltoken": None,
                 "filledshares": "0"}
        self.connection.orderBook.return_value = {"status": True, "data": [order]}
        self.refresh(self.at)
        self.assertEqual(self.trader._completion_blockers(self.at), ("Broker reports unresolved orders",))
        order.update(status="cancelled", orderstatus="cancelled")
        later = self.at + timedelta(seconds=1)
        self.refresh(later)
        self.assertEqual(self.trader._completion_blockers(later), ())
        self.assertEqual(self.trader.capital.refresh(later).available_capital, Decimal("0"))

    def test_ambiguous_failed_or_stale_broker_read_never_means_flat(self) -> None:
        self.refresh(self.at)
        stale = self.at + timedelta(seconds=61)
        self.assertIsNone(self.trader.broker_account_view(stale))
        for data in (None, [dict(self.position, netqty="0.5")], [self.position, self.position]):
            with self.subTest(data=data):
                self.connection.position.return_value = {"status": True, "data": data}
                self.refresh(stale)
                self.assertIsNone(self.trader.broker_account_view(stale))
                self.assertEqual(self.trader._completion_blockers(stale), ("Broker account state is unavailable",))


class RuntimeSmokeTests(unittest.TestCase):
    def test_cloud_application_imports(self) -> None:
        self.assertEqual(app.title, "Panther Trading Engine")

    def test_cloud_image_includes_websocket_server_transport(self) -> None:
        project_dir = Path(__file__).resolve().parents[1]
        requirements = (project_dir / "requirements.lock.txt").read_text(
            encoding="utf-8"
        )
        dockerfile = (project_dir / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("websockets==16.1.1", requirements.splitlines())
        self.assertIn('"--ws", "websockets-sansio"', dockerfile)
        self.assertIn("mkdir -p /data /exports", dockerfile)
        self.assertIn("chown -R panther:panther /data /exports", dockerfile)

    def test_cloud_runtime_replaces_client_storage_paths(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        config["regime_detection"]["storage_path"] = (
            r"C:\client\regime.json"
        )

        normalized = normalize_cloud_runtime_paths(config)

        self.assertEqual(
            normalized["regime_detection"]["storage_path"],
            str(
                RUNTIME_DATA_DIR
                / "VRmarketRegime"
                / "CallVRdata"
                / "regime_storage.json"
            ),
        )
        self.assertNotIn("scrip_master", normalized)

    def test_cloud_status_uses_open_positions_api(self) -> None:
        class PositionManagerStub:
            def get_open_positions(self):
                return [
                    {"unrealized_pnl": 12.5},
                    {"unrealized_pnl": -2.0},
                ]

        class StrategyStub:
            position_manager = PositionManagerStub()

        active_trade, pnl = summarize_strategy_position(StrategyStub())

        self.assertTrue(active_trade)
        self.assertEqual(pnl, 10.5)

    def test_live_status_uses_shared_broker_evidence_for_active_trade(self) -> None:
        manager = SimpleNamespace(daily_risk_status={},
                                  get_open_positions=Mock(return_value=[{"unrealized_pnl": 10.5}]))
        broker = {"verified": False, "positions": [{"net_quantity": 65}],
                  "blocker": "Broker trade book is unavailable or invalid"}
        trader = SimpleNamespace(
            config={"run_profile": "STREAM_LIVE"}, broker_account_status=Mock(
                return_value=SimpleNamespace(summary=lambda: broker)),
            position_manager=manager, _recovery_needs_operator=False, last_export_path=None, finalization_errors=[],
        )
        state = SimpleNamespace(lock=nullcontext(), cloud_run={}, strategy_instance=SimpleNamespace(
            position_manager=manager), runner=SimpleNamespace(trader=trader), lifecycle_status="running",
            current_params={})
        with patch("myQuant.main.state", state), patch("myQuant.main.public_artifact_manifest", return_value={}), \
                patch("myQuant.main.public_cloud_run_state", return_value={}):
            status = asyncio.run(get_status())
            self.assertIsNone(status["active_trade"])
            self.assertIsNone(status["pnl"])
            self.assertEqual(status["broker_account"], broker)
            manager.get_open_positions.assert_not_called()
            broker.update(verified=True, positions=[], blocker=None)
            self.assertFalse(asyncio.run(get_status())["active_trade"])

    def test_file_paper_defaults_validate_and_freeze(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        frozen = validate_and_freeze_config(config)

        self.assertIsInstance(frozen, MappingProxyType)
        self.assertEqual(frozen["run_profile"], "FILE_PAPER")
        self.assertEqual(frozen["execution"]["kind"], "PAPER")

    def test_stream_paper_defaults_validate_and_freeze_offline(self) -> None:
        config = add_contract_snapshot(
            create_config_from_defaults(RunProfile.STREAM_PAPER)
        )
        frozen = validate_and_freeze_config(config)

        self.assertIsInstance(frozen, MappingProxyType)
        self.assertEqual(frozen["run_profile"], "STREAM_PAPER")
        self.assertEqual(frozen["execution"]["kind"], "PAPER")

    def test_frozen_stream_config_converts_to_json_payload(self) -> None:
        config = add_contract_snapshot(
            create_config_from_defaults(RunProfile.STREAM_PAPER)
        )
        frozen = validate_and_freeze_config(config)

        payload = config_to_json_dict(frozen)

        self.assertIsInstance(payload, dict)
        self.assertIsInstance(payload["execution"], dict)
        self.assertEqual(payload["run_profile"], "STREAM_PAPER")
        json.dumps(payload)

    def test_stream_paper_runtime_composes_offline(self) -> None:
        config = add_contract_snapshot(
            create_config_from_defaults(RunProfile.STREAM_PAPER)
        )
        frozen = validate_and_freeze_config(config)

        components = build_runtime_components(
            frozen,
            PRODUCTION_FACTORIES,
        )

        self.assertEqual(components.profile, RunProfile.STREAM_PAPER)
        self.assertEqual(
            components.source.contract_snapshot_status.symbol,
            "NIFTY",
        )
        self.assertEqual(
            components.source.contract_snapshot_status.token,
            "99926000",
        )

    def test_stream_profile_requires_laptop_contract_snapshot(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)

        with self.assertRaisesRegex(ValueError, "contract_snapshot"):
            validate_and_freeze_config(config)

    def test_stream_profile_rejects_stale_contract_snapshot(self) -> None:
        config = add_contract_snapshot(
            create_config_from_defaults(RunProfile.STREAM_PAPER)
        )
        config["instrument"]["contract_snapshot"]["master_as_of"] = (
            "2020-01-01T00:00:00+00:00"
        )

        with self.assertRaisesRegex(ValueError, "snapshot is stale"):
            validate_and_freeze_config(config)

    def test_stream_profile_rejects_mapping_snapshot_lot_mismatch(self) -> None:
        config = add_contract_snapshot(
            create_config_from_defaults(RunProfile.STREAM_PAPER)
        )
        config["instrument_mappings"]["NIFTY"]["lot_size"] = 999

        with self.assertRaisesRegex(ValueError, "lot_size does not match"):
            validate_and_freeze_config(config)

    def test_stream_live_execution_remains_locked(self) -> None:
        executor = build_executor({})

        with self.assertRaisesRegex(
            RuntimeError,
            "STREAM_LIVE execution remains intentionally locked",
        ):
            executor.preflight()

    def test_runtime_data_directory_can_be_injected(self) -> None:
        data_dir = Path(__file__).resolve().parent / ".runtime-data-smoke"
        environment = dict(os.environ)
        environment["MYQUANT_DATA_DIR"] = str(data_dir)
        command = (
            "from myQuant.config.defaults import COMMON_CONFIG, RUNTIME_DATA_DIR; "
            "print(RUNTIME_DATA_DIR); "
            "print('scrip_master' in COMMON_CONFIG)"
        )
        result = subprocess.run(
            [sys.executable, "-c", command],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
        output_lines = result.stdout.strip().splitlines()

        self.assertEqual(Path(output_lines[0]), data_dir)
        self.assertEqual(output_lines[1], "False")


if __name__ == "__main__":
    unittest.main()
