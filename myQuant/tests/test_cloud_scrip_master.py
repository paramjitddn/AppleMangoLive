import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from myQuant.utils.cache_manager import refresh_openapi_scrip_master
from myQuant.utils.clock import configure_market_timezone


class _MasterResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class CloudScripMasterTests(unittest.TestCase):
    def setUp(self):
        configure_market_timezone("Asia/Kolkata")

    def test_cloud_refresh_writes_complete_master_atomically(self):
        payload = [
            {
                "symbol": "NIFTY25AUG2624000CE",
                "token": "12345",
                "exch_seg": "NFO",
                "lotsize": "75",
            }
        ]
        with tempfile.TemporaryDirectory() as directory, patch(
            "myQuant.utils.cache_manager.requests.get",
            return_value=_MasterResponse(payload),
        ) as get_mock:
            path = Path(directory) / "smartapi" / "OpenAPIScripMaster.json"
            result = refresh_openapi_scrip_master(
                {
                    "cache_path": str(path),
                    "url": "https://example.test/master.json",
                    "request_timeout_seconds": 15,
                }
            )

            self.assertEqual(result["contracts"], 1)
            self.assertTrue(path.exists())
            self.assertNotIn(".tmp", path.read_text(encoding="utf-8"))
            self.assertEqual(path.read_text(encoding="utf-8").count("NIFTY25AUG2624000CE"), 1)
            get_mock.assert_called_once_with(
                "https://example.test/master.json",
                timeout=15.0,
            )

    def test_empty_cloud_master_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "myQuant.utils.cache_manager.requests.get",
            return_value=_MasterResponse([]),
        ):
            with self.assertRaisesRegex(ValueError, "no contract rows"):
                refresh_openapi_scrip_master(
                    {
                        "cache_path": str(Path(directory) / "master.json"),
                        "url": "https://example.test/master.json",
                        "request_timeout_seconds": 15,
                    }
                )

    def test_cloud_refresh_endpoint_returns_remote_refresh_result(self):
        from myQuant.main import refresh_cloud_scrip_master

        expected = {
            "path": "/data/smartapi/OpenAPIScripMaster.json",
            "contracts": 123,
            "refreshed_at": "2026-08-21T12:00:00+05:30",
        }
        with patch(
            "myQuant.main.refresh_openapi_scrip_master",
            return_value=expected,
        ) as refresh_mock:
            result = asyncio.run(refresh_cloud_scrip_master())

        self.assertEqual(result, {"status": "refreshed", **expected})
        refresh_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
