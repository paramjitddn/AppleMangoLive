"""Single-writer SmartAPI session bundle for concurrent paper engines.

The authority is intentionally separate from the trading engines.  It is the
only component allowed to call ``generateSession``.  Trading containers mount
the resulting bundle read-only and fail closed when it is missing, expired, or
belongs to a different SmartAPI identity.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Iterator, Mapping
import uuid


SCHEMA = "SMARTAPI_SHARED_SESSION_V1"
DEFAULT_SESSION_PATH = Path("/shared-session/session.json")
DEFAULT_LOCK_PATH = Path("/shared-session/session.lock")
REQUIRED_TOKEN_FIELDS = ("jwt_token", "feed_token", "refresh_token")


class SharedSessionError(RuntimeError):
    """Raised when the shared broker session cannot be trusted."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _api_key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _parse_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SharedSessionError(f"Shared SmartAPI session has no {field}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SharedSessionError(
            f"Shared SmartAPI session has invalid {field}"
        ) from exc
    if parsed.tzinfo is None:
        raise SharedSessionError(
            f"Shared SmartAPI session {field} must be timezone-aware"
        )
    return parsed.astimezone(timezone.utc)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise SharedSessionError(
            f"Shared SmartAPI session is unreadable: {path}"
        ) from exc
    if not isinstance(payload, dict):
        raise SharedSessionError("Shared SmartAPI session must be a JSON object")
    return payload


def validate_shared_session_bundle(
    payload: Mapping[str, Any],
    *,
    api_key: str,
    client_code: str,
    at: datetime | None = None,
    minimum_remaining: timedelta = timedelta(0),
) -> dict[str, Any]:
    """Return a normalized bundle or fail closed without exposing tokens."""
    if payload.get("schema") != SCHEMA:
        raise SharedSessionError("Unsupported shared SmartAPI session schema")
    if payload.get("client_code") != client_code:
        raise SharedSessionError(
            "Shared SmartAPI session belongs to a different client code"
        )
    if payload.get("api_key_sha256") != _api_key_fingerprint(api_key):
        raise SharedSessionError(
            "Shared SmartAPI session belongs to a different API key"
        )
    for field in REQUIRED_TOKEN_FIELDS:
        if not isinstance(payload.get(field), str) or not payload[field].strip():
            raise SharedSessionError(
                f"Shared SmartAPI session has no {field}"
            )
    if not isinstance(payload.get("session_id"), str) or not payload[
        "session_id"
    ].strip():
        raise SharedSessionError("Shared SmartAPI session has no session_id")

    issued_at = _parse_timestamp(payload.get("issued_at"), "issued_at")
    expires_at = _parse_timestamp(payload.get("expires_at"), "expires_at")
    current = (at or _utc_now()).astimezone(timezone.utc)
    if expires_at <= issued_at:
        raise SharedSessionError(
            "Shared SmartAPI session expiry does not follow issuance"
        )
    if expires_at <= current + minimum_remaining:
        raise SharedSessionError("Shared SmartAPI session is expired or too close to expiry")
    return dict(payload)


def load_shared_session_bundle(
    path: str | os.PathLike[str],
    *,
    api_key: str,
    client_code: str,
    at: datetime | None = None,
    minimum_remaining: timedelta = timedelta(0),
) -> dict[str, Any]:
    return validate_shared_session_bundle(
        _read_json(Path(path)),
        api_key=api_key,
        client_code=client_code,
        at=at,
        minimum_remaining=minimum_remaining,
    )


@contextmanager
def _exclusive_file_lock(path: Path) -> Iterator[None]:
    """Hold one cross-process byte lock while inspecting/issuing a session."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_bundle_atomically(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o644)
        os.replace(temporary_path, path)
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def _issue_session(
    credentials: Mapping[str, str],
    *,
    smartconnect_factory: Callable[..., Any],
    at: datetime,
    ttl: timedelta,
) -> dict[str, Any]:
    try:
        import pyotp
    except ImportError as exc:
        raise SharedSessionError("pyotp is required by the session authority") from exc

    api_key = credentials["api_key"]
    client_code = credentials["client_code"]
    smartapi = smartconnect_factory(api_key=api_key)
    response = smartapi.generateSession(
        client_code,
        credentials["pin"],
        pyotp.TOTP(credentials["totp_secret"]).now(),
    )
    if not isinstance(response, Mapping) or response.get("status") is not True:
        raise SharedSessionError("SmartAPI session generation was rejected")
    data = response.get("data")
    if not isinstance(data, Mapping):
        raise SharedSessionError("SmartAPI session response has no data object")

    jwt_token = data.get("jwtToken")
    feed_token = data.get("feedToken") or smartapi.getfeedToken()
    refresh_token = data.get("refreshToken")
    for label, value in (
        ("jwtToken", jwt_token),
        ("feedToken", feed_token),
        ("refreshToken", refresh_token),
    ):
        if not isinstance(value, str) or not value.strip():
            raise SharedSessionError(
                f"SmartAPI session response has no {label}"
            )

    return {
        "schema": SCHEMA,
        "session_id": uuid.uuid4().hex,
        "client_code": client_code,
        "api_key_sha256": _api_key_fingerprint(api_key),
        "jwt_token": jwt_token,
        "feed_token": feed_token,
        "refresh_token": refresh_token,
        "issued_at": at.astimezone(timezone.utc).isoformat(),
        "expires_at": (at.astimezone(timezone.utc) + ttl).isoformat(),
    }


def ensure_shared_session(
    *,
    credentials: Mapping[str, str],
    session_path: str | os.PathLike[str] = DEFAULT_SESSION_PATH,
    lock_path: str | os.PathLike[str] = DEFAULT_LOCK_PATH,
    ttl: timedelta = timedelta(hours=20),
    minimum_remaining: timedelta = timedelta(minutes=30),
    at: datetime | None = None,
    smartconnect_factory: Callable[..., Any] | None = None,
    allow_issue: bool = True,
) -> dict[str, Any]:
    """Reuse a valid bundle or issue exactly one replacement under a lock."""
    required = ("api_key", "client_code", "pin", "totp_secret")
    missing = [name for name in required if not credentials.get(name, "").strip()]
    if missing:
        raise SharedSessionError(
            "Session authority credentials are incomplete: " + ", ".join(missing)
        )
    if ttl <= timedelta(0):
        raise SharedSessionError("Shared SmartAPI session TTL must be positive")

    current = (at or _utc_now()).astimezone(timezone.utc)
    target = Path(session_path)
    with _exclusive_file_lock(Path(lock_path)):
        if target.exists():
            existing = _read_json(target)
            try:
                bundle = validate_shared_session_bundle(
                    existing,
                    api_key=credentials["api_key"],
                    client_code=credentials["client_code"],
                    at=current,
                    minimum_remaining=minimum_remaining,
                )
            except SharedSessionError as exc:
                # Never overwrite an unknown identity or unknown schema.  Only
                # a correctly identified, expired bundle may be rotated.
                if existing.get("schema") != SCHEMA:
                    raise
                if existing.get("client_code") != credentials["client_code"]:
                    raise
                if existing.get("api_key_sha256") != _api_key_fingerprint(
                    credentials["api_key"]
                ):
                    raise
                if "expired or too close to expiry" not in str(exc):
                    raise
            else:
                return {
                    "status": "reused",
                    "session_id": bundle["session_id"],
                    "issued_at": bundle["issued_at"],
                    "expires_at": bundle["expires_at"],
                }

        if not allow_issue:
            raise SharedSessionError(
                "No reusable shared SmartAPI session is available while an "
                "engine is active; token rotation is forbidden"
            )

        if smartconnect_factory is None:
            try:
                from SmartApi import SmartConnect
            except ImportError as exc:
                raise SharedSessionError(
                    "smartapi-python is required by the session authority"
                ) from exc
            smartconnect_factory = SmartConnect

        bundle = _issue_session(
            credentials,
            smartconnect_factory=smartconnect_factory,
            at=current,
            ttl=ttl,
        )
        _write_bundle_atomically(target, bundle)
        return {
            "status": "issued",
            "session_id": bundle["session_id"],
            "issued_at": bundle["issued_at"],
            "expires_at": bundle["expires_at"],
        }


def _credentials_from_environment() -> dict[str, str]:
    return {
        "api_key": os.environ.get("API_KEY", "").strip(),
        "client_code": os.environ.get("CLIENT_ID", "").strip(),
        "pin": os.environ.get("PASSWORD", "").strip(),
        "totp_secret": os.environ.get("SMARTAPI_TOTP_SECRET", "").strip(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Issue or reuse the shared SmartAPI session bundle"
    )
    parser.add_argument("command", choices=("ensure",))
    parser.add_argument(
        "--session-file",
        default=os.environ.get(
            "MYQUANT_SHARED_SESSION_FILE", str(DEFAULT_SESSION_PATH)
        ),
    )
    parser.add_argument(
        "--lock-file",
        default=os.environ.get(
            "MYQUANT_SHARED_SESSION_LOCK", str(DEFAULT_LOCK_PATH)
        ),
    )
    parser.add_argument(
        "--ttl-hours",
        type=float,
        default=float(os.environ.get("SMARTAPI_SESSION_TTL_HOURS", "20")),
    )
    parser.add_argument(
        "--reuse-only",
        action="store_true",
        help="Fail instead of issuing a token when another engine is active",
    )
    arguments = parser.parse_args(argv)
    result = ensure_shared_session(
        credentials=_credentials_from_environment(),
        session_path=arguments.session_file,
        lock_path=arguments.lock_file,
        ttl=timedelta(hours=arguments.ttl_hours),
        allow_issue=not arguments.reuse_only,
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
