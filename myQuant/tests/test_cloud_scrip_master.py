from datetime import datetime, timezone
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from myQuant.core.tick_gate import TickClassifier
from myQuant.gui.noCamel1 import UnifiedTradingGUI
from myQuant.main import app, start_bot
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults
from myQuant.utils.cache_manager import (
    build_contract_snapshot_from_cache,
    fetch_and_cache_symbols,
)
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.contract_snapshot import CONTRACT_SNAPSHOT_SCHEMA


class _MasterResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class ContractSnapshotTests(unittest.TestCase):
    def setUp(self):
        configure_market_timezone("Asia/Kolkata")
        self.row = {
            "symbol": "NIFTY25AUG2624000CE",
            "token": "12345",
            "exch_seg": "NFO",
            "lotsize": "75",
            "tick_size": "5.000000",
            "instrumenttype": "OPTIDX",
            "expiry": "25AUG2026",
        }

    def _temporary_directory(self):
        return tempfile.TemporaryDirectory()

    def test_laptop_refresh_writes_master_and_compact_cache(self):
        with self._temporary_directory() as directory, patch(
            "myQuant.utils.cache_manager.requests.get",
            return_value=_MasterResponse([self.row]),
        ):
            cache_path = Path(directory) / "smartapi" / "symbol_cache.json"
            symbols = fetch_and_cache_symbols(
                str(cache_path),
                "https://example.test/master.json",
            )

            master_path = cache_path.with_name("OpenAPIScripMaster.json")
            self.assertEqual(symbols[self.row["symbol"]], self.row["token"])
            self.assertEqual(json.loads(master_path.read_text("utf-8")), [self.row])
            self.assertFalse(master_path.with_suffix(".json.tmp").exists())
            self.assertFalse(Path(f"{cache_path}.tmp").exists())

    def test_snapshot_is_built_from_exact_laptop_row(self):
        with self._temporary_directory() as directory:
            path = Path(directory) / "OpenAPIScripMaster.json"
            path.write_text(json.dumps([self.row]), encoding="utf-8")

            snapshot = build_contract_snapshot_from_cache(
                symbol=self.row["symbol"],
                token=self.row["token"],
                exchange="NFO",
                instrument_type="Index Options",
                fallback_tick_size=0.05,
                master_path=str(path),
            )

        self.assertEqual(snapshot["schema_version"], CONTRACT_SNAPSHOT_SCHEMA)
        self.assertEqual(snapshot["lot_size"], 75)
        self.assertEqual(snapshot["tick_size"], 0.05)
        self.assertEqual(snapshot["instrument_type"], "OPTIDX")
        self.assertEqual(len(snapshot["source_row_sha256"]), 64)

    def test_snapshot_rejects_a_symbol_token_pair_not_in_master(self):
        with self._temporary_directory() as directory:
            path = Path(directory) / "OpenAPIScripMaster.json"
            path.write_text(json.dumps([self.row]), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "not present"):
                build_contract_snapshot_from_cache(
                    symbol=self.row["symbol"],
                    token="wrong-token",
                    exchange="NFO",
                    instrument_type="Index Options",
                    fallback_tick_size=0.05,
                    master_path=str(path),
                )

    def test_ec2_has_no_scrip_master_refresh_route(self):
        paths = {route.path for route in app.routes}
        self.assertNotIn("/scrip-master/refresh", paths)

    def test_ec2_rejects_stream_start_without_snapshot_before_thread_start(self):
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)

        with self.assertRaises(HTTPException) as raised:
            asyncio.run(start_bot(config))

        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("contract_snapshot", raised.exception.detail)

    def test_broker_tick_token_must_match_snapshot(self):
        config = {
            "feed_health": {
                "max_consecutive_duplicate_exchange_timestamps": 5,
                "max_price_jump_fraction": 0.2,
                "require_monotonic_exchange_timestamp": True,
                "max_clock_delta_sec": 3.0,
            },
            "instrument": {
                "contract_snapshot": {
                    "symbol": self.row["symbol"],
                    "token": self.row["token"],
                }
            },
        }
        classifier = TickClassifier(config)
        instant = datetime.now(timezone.utc)
        base_tick = {
            "source": "BROKER_STREAM",
            "symbol": self.row["symbol"],
            "instrument_token": self.row["token"],
            "raw_price": 10000,
            "raw_volume": 10,
            "exchange_timestamp": instant,
            "ingest_ts": instant,
        }

        matched = classifier.classify(base_tick, connection_generation=1)
        mismatched = classifier.classify(
            {**base_tick, "instrument_token": "99999"},
            connection_generation=1,
        )

        self.assertTrue(matched.identity_valid)
        self.assertFalse(mismatched.identity_valid)
        self.assertIn("BROKER_TOKEN_MISMATCH", mismatched.reasons)


class PaperContractSelectionTests(unittest.TestCase):
    class _Variable:
        def __init__(self):
            self.value = "stale"

        def set(self, value):
            self.value = value

    class _Listbox:
        def curselection(self):
            return (0,)

        def get(self, index):
            self.last_index = index
            return "NIFTY01SEP2625000CE"

    class _Button:
        def configure(self, **kwargs):
            self.state = kwargs["state"]

    def test_stream_paper_selection_is_resolved_from_current_cache(self):
        gui = type("GuiStub", (), {})()
        gui.ft_symbols_listbox = self._Listbox()
        gui.ft_symbol = self._Variable()
        gui.ft_token = self._Variable()

        with patch(
            "myQuant.gui.noCamel1.load_symbol_cache",
            return_value={"NIFTY01SEP2625000CE": "12345"},
        ):
            selected = UnifiedTradingGUI._selected_paper_contract(gui)

        self.assertEqual(selected, ("NIFTY01SEP2625000CE", "12345"))
        self.assertEqual(gui.ft_symbol.value, selected[0])
        self.assertEqual(gui.ft_token.value, selected[1])

    def test_cloud_paper_start_is_disabled_during_master_refresh(self):
        gui = type("GuiStub", (), {})()
        gui._local_cache_refresh_active = True
        gui.btn_cloud_paper_start = self._Button()

        UnifiedTradingGUI._set_session_control_state(gui)

        self.assertEqual(gui.btn_cloud_paper_start.state, "disabled")


if __name__ == "__main__":
    unittest.main()
