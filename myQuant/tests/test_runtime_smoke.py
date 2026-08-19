from types import MappingProxyType
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from myQuant.main import (
    app,
    normalize_cloud_runtime_paths,
    summarize_strategy_position,
)
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.live.profiles.stream_live import build_executor
from myQuant.live.runtime_composition import (
    PRODUCTION_FACTORIES,
    build_runtime_components,
)
from myQuant.utils.config_helper import (
    RunProfile,
    config_to_json_dict,
    create_config_from_defaults,
    validate_and_freeze_config,
)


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

    def test_cloud_runtime_replaces_client_storage_paths(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        config["scrip_master"]["cache_path"] = r"C:\client\master.json"
        config["regime_detection"]["storage_path"] = (
            r"C:\client\regime.json"
        )

        normalized = normalize_cloud_runtime_paths(config)

        self.assertEqual(
            normalized["scrip_master"]["cache_path"],
            str(RUNTIME_DATA_DIR / "smartapi" / "OpenAPIScripMaster.json"),
        )
        self.assertEqual(
            normalized["regime_detection"]["storage_path"],
            str(
                RUNTIME_DATA_DIR
                / "VRmarketRegime"
                / "CallVRdata"
                / "regime_storage.json"
            ),
        )
        self.assertEqual(config["scrip_master"]["cache_path"], r"C:\client\master.json")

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

    def test_file_paper_defaults_validate_and_freeze(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        frozen = validate_and_freeze_config(config)

        self.assertIsInstance(frozen, MappingProxyType)
        self.assertEqual(frozen["run_profile"], "FILE_PAPER")
        self.assertEqual(frozen["execution"]["kind"], "PAPER")

    def test_stream_paper_defaults_validate_and_freeze_offline(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        frozen = validate_and_freeze_config(config)

        self.assertIsInstance(frozen, MappingProxyType)
        self.assertEqual(frozen["run_profile"], "STREAM_PAPER")
        self.assertEqual(frozen["execution"]["kind"], "PAPER")

    def test_frozen_stream_config_converts_to_json_payload(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        frozen = validate_and_freeze_config(config)

        payload = config_to_json_dict(frozen)

        self.assertIsInstance(payload, dict)
        self.assertIsInstance(payload["execution"], dict)
        self.assertEqual(payload["run_profile"], "STREAM_PAPER")
        json.dumps(payload)

    def test_stream_paper_runtime_composes_offline(self) -> None:
        master_path = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "OpenAPIScripMaster.json"
        )
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        config["scrip_master"]["cache_path"] = str(master_path)
        config["scrip_master"]["max_age_seconds"] = 3153600000.0
        frozen = validate_and_freeze_config(config)

        components = build_runtime_components(
            frozen,
            PRODUCTION_FACTORIES,
        )

        self.assertEqual(components.profile, RunProfile.STREAM_PAPER)
        self.assertTrue(components.source.scrip_master_status.fresh)
        self.assertEqual(
            components.source.scrip_master_status.token,
            "99926000",
        )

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
            "print(COMMON_CONFIG['scrip_master']['cache_path'])"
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
        self.assertEqual(
            Path(output_lines[1]),
            data_dir / "smartapi" / "OpenAPIScripMaster.json",
        )


if __name__ == "__main__":
    unittest.main()
