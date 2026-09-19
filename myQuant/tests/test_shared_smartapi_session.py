import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from myQuant.live.shared_smartapi_session import (
    SCHEMA,
    SharedSessionError,
    ensure_shared_session,
    load_shared_session_bundle,
)


NOW = datetime(2026, 9, 19, 3, 30, tzinfo=timezone.utc)
CREDENTIALS = {
    "api_key": "api-key",
    "client_code": "client-code",
    "pin": "1234",
    "totp_secret": "JBSWY3DPEHPK3PXP",
}


class SharedSmartApiSessionTests(unittest.TestCase):
    def temporary_directory(self):
        return tempfile.TemporaryDirectory(dir=Path(__file__).parent)

    def test_two_ensures_issue_exactly_one_session(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            client = Mock()
            client.generateSession.return_value = {
                "status": True,
                "data": {
                    "jwtToken": "jwt",
                    "feedToken": "feed",
                    "refreshToken": "refresh",
                },
            }
            factory = Mock(return_value=client)
            with patch("pyotp.TOTP.now", return_value="654321"):
                first = ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=root / "session.json",
                    lock_path=root / "session.lock",
                    at=NOW,
                    smartconnect_factory=factory,
                )
                second = ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=root / "session.json",
                    lock_path=root / "session.lock",
                    at=NOW + timedelta(minutes=1),
                    smartconnect_factory=factory,
                )

            self.assertEqual(first["status"], "issued")
            self.assertEqual(second["status"], "reused")
            self.assertEqual(first["session_id"], second["session_id"])
            factory.assert_called_once_with(api_key="api-key")
            client.generateSession.assert_called_once_with(
                "client-code", "1234", "654321"
            )

    def test_bundle_contains_complete_websocket_tokens(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            client = Mock()
            client.generateSession.return_value = {
                "status": True,
                "data": {
                    "jwtToken": "jwt",
                    "feedToken": "feed",
                    "refreshToken": "refresh",
                },
            }
            with patch("pyotp.TOTP.now", return_value="654321"):
                ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=root / "session.json",
                    lock_path=root / "session.lock",
                    at=NOW,
                    smartconnect_factory=Mock(return_value=client),
                )
            payload = json.loads((root / "session.json").read_text())
            self.assertEqual(payload["schema"], SCHEMA)
            self.assertEqual(payload["jwt_token"], "jwt")
            self.assertEqual(payload["feed_token"], "feed")
            self.assertEqual(payload["refresh_token"], "refresh")
            self.assertNotIn("pin", payload)
            self.assertNotIn("totp_secret", payload)

    def test_identity_mismatch_fails_closed_without_login(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            session_path = root / "session.json"
            session_path.write_text(
                json.dumps(
                    {
                        "schema": SCHEMA,
                        "session_id": "existing",
                        "client_code": "someone-else",
                        "api_key_sha256": "wrong",
                        "jwt_token": "jwt",
                        "feed_token": "feed",
                        "refresh_token": "refresh",
                        "issued_at": NOW.isoformat(),
                        "expires_at": (NOW + timedelta(hours=20)).isoformat(),
                    }
                )
            )
            factory = Mock()
            with self.assertRaisesRegex(SharedSessionError, "different client"):
                ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=session_path,
                    lock_path=root / "session.lock",
                    at=NOW,
                    smartconnect_factory=factory,
                )
            factory.assert_not_called()

    def test_consumer_rejects_expired_bundle(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            client = Mock()
            client.generateSession.return_value = {
                "status": True,
                "data": {
                    "jwtToken": "jwt",
                    "feedToken": "feed",
                    "refreshToken": "refresh",
                },
            }
            with patch("pyotp.TOTP.now", return_value="654321"):
                ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=root / "session.json",
                    lock_path=root / "session.lock",
                    at=NOW,
                    ttl=timedelta(hours=1),
                    minimum_remaining=timedelta(0),
                    smartconnect_factory=Mock(return_value=client),
                )
            with self.assertRaisesRegex(SharedSessionError, "expired"):
                load_shared_session_bundle(
                    root / "session.json",
                    api_key=CREDENTIALS["api_key"],
                    client_code=CREDENTIALS["client_code"],
                    at=NOW + timedelta(hours=2),
                )

    def test_reuse_only_never_issues_a_missing_session(self) -> None:
        with self.temporary_directory() as directory:
            root = Path(directory)
            factory = Mock()
            with self.assertRaisesRegex(SharedSessionError, "rotation is forbidden"):
                ensure_shared_session(
                    credentials=CREDENTIALS,
                    session_path=root / "session.json",
                    lock_path=root / "session.lock",
                    at=NOW,
                    smartconnect_factory=factory,
                    allow_issue=False,
                )
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
