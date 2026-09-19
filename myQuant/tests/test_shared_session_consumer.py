from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.live.login import SmartAPISessionManager
from myQuant.live.shared_smartapi_session import ensure_shared_session


CREDENTIALS = {
    "api_key": "api-key",
    "client_code": "client-code",
    "pin": "1234",
    "totp_secret": "JBSWY3DPEHPK3PXP",
}


class SharedSessionConsumerTests(unittest.TestCase):
    def temporary_directory(self):
        return tempfile.TemporaryDirectory(dir=Path(__file__).parent)

    def create_bundle(self, root: Path) -> Path:
        issuer = Mock()
        issuer.generateSession.return_value = {
            "status": True,
            "data": {
                "jwtToken": "jwt",
                "feedToken": "feed",
                "refreshToken": "refresh",
            },
        }
        path = root / "session.json"
        with patch("pyotp.TOTP.now", return_value="654321"):
            ensure_shared_session(
                credentials=CREDENTIALS,
                session_path=path,
                lock_path=root / "session.lock",
                at=datetime.now(timezone.utc),
                smartconnect_factory=Mock(return_value=issuer),
            )
        return path

    def test_consumer_loads_complete_bundle_without_login(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            path = self.create_bundle(root)
            client = Mock()
            factory = Mock(return_value=client)
            with (
                patch.dict(
                    "os.environ",
                    {"MYQUANT_SHARED_SESSION_REQUIRED": "1"},
                    clear=False,
                ),
                patch("myQuant.live.login.SESSION_FILE", str(path)),
                patch("myQuant.live.login.SmartConnect", factory),
            ):
                manager = SmartAPISessionManager(
                    "api-key", "client-code", "", ""
                )
                loaded = manager.get_smartconnect(allow_login=False)

            self.assertIs(loaded, client)
            self.assertEqual(manager.session_info["feed_token"], "feed")
            client.setAccessToken.assert_called_once_with("jwt")
            client.setRefreshToken.assert_called_once_with("refresh")
            client.setFeedToken.assert_called_once_with("feed")
            self.assertFalse(client.generateSession.called)

    def test_consumer_never_falls_back_to_login(self) -> None:
        with self.temporary_directory() as directory:
            missing = Path(directory) / "missing.json"
            with (
                patch.dict(
                    "os.environ",
                    {"MYQUANT_SHARED_SESSION_REQUIRED": "1"},
                    clear=False,
                ),
                patch("myQuant.live.login.SESSION_FILE", str(missing)),
                patch("myQuant.live.login.SmartConnect", Mock()),
            ):
                manager = SmartAPISessionManager(
                    "api-key", "client-code", "1234", "totp"
                )
                with self.assertRaisesRegex(RuntimeError, "consumer login is disabled"):
                    manager.get_smartconnect(allow_login=False)

    def test_disconnect_does_not_terminate_shared_session(self) -> None:
        adapter = BrokerAdapter.__new__(BrokerAdapter)
        connection = Mock()
        adapter.connection = connection
        adapter.credentials = {"client_code": "client-code"}
        adapter.ws_streamer = None
        adapter._close_tick_logging = Mock()
        adapter.stream_status = "streaming"
        adapter.streaming_mode = True
        adapter.feed_active = True

        with patch.dict(
            "os.environ", {"MYQUANT_SHARED_SESSION_REQUIRED": "true"}, clear=False
        ):
            adapter.disconnect()

        connection.terminateSession.assert_not_called()
        self.assertIsNone(adapter.connection)
        self.assertFalse(adapter.streaming_mode)
        self.assertFalse(adapter.feed_active)


if __name__ == "__main__":
    unittest.main()
