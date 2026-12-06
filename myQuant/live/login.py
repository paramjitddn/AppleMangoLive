"""
live/login.py

SmartAPI login and session management for the unified trading system.

- Handles API key, client code, PIN, TOTP for Angel One session creation.
- Provides method for authenticated SmartConnect client (for streaming/tick data).
- Designed for GUI- or CLI-driven login with explicit user control and safety.
- Saves and loads session tokens from disk to avoid repeated logins.
"""

import os
import json
import logging
from pathlib import Path
from datetime import datetime
from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.live.shared_smartapi_session import (
    SCHEMA as SHARED_SESSION_SCHEMA,
    load_shared_session_bundle,
)
from myQuant.utils.clock import now
from typing import Optional

try:
    from SmartApi import SmartConnect
except ImportError:
    SmartConnect = None
    logging.warning("SmartAPI client not installed. install with `pip install smartapi-python`.")

try:
    import pyotp
except ImportError:
    pyotp = None
    logging.warning("pyotp not installed. Install with `pip install pyotp` for dynamic TOTP generation.")

SESSION_FILE = str(
    Path(
        os.environ.get(
            "MYQUANT_SESSION_FILE",
            str(RUNTIME_DATA_DIR / "auth" / "auth_token.json"),
        )
    )
)


def shared_session_required() -> bool:
    return os.environ.get("MYQUANT_SHARED_SESSION_REQUIRED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _rest_access_token(value: str) -> str:
    token = str(value or '').strip()
    while token.lower().startswith('bearer '):
        token = token[7:].strip()
    return token

class SmartAPISessionManager:
    def __init__(self, api_key: str, client_code: str, pin: str, totp_secret: str):
        self.api_key = api_key
        self.client_code = client_code
        self.pin = pin
        self.totp_secret = totp_secret  # Store TOTP secret for dynamic generation
        self.session = None
        self.session_info = {}
        if SmartConnect is None:
            raise ImportError("SmartAPI client is not installed.")

    def login(self, *, persist: bool = True) -> dict:
        """
        Authenticate with SmartAPI and optionally save tokens to SESSION_FILE.
        Only called when cached token is invalid/expired.
        Returns:
            dict with tokens, may raise Exception on auth failure
        """
        smartapi = SmartConnect(api_key=self.api_key)
        try:
            if pyotp is None:
                raise ImportError(
                    "pyotp is not installed. Install with `pip install pyotp` "
                    "for TOTP generation."
                )
            # Generate fresh TOTP token using the secret
            fresh_totp = pyotp.TOTP(self.totp_secret).now()
            logging.info("🔑 Generating fresh TOTP and logging in to SmartAPI...")
            
            res = smartapi.generateSession(self.client_code, self.pin, fresh_totp)
            jwt_token = res["data"]["jwtToken"]
            feed_token = res["data"].get("feedToken") or smartapi.getfeedToken()
            refresh_token = res["data"].get("refreshToken")
            profile = smartapi.getProfile(refresh_token)["data"]
            if not persist and (not isinstance(profile, dict)
                                or str(profile.get("clientcode", "")).upper() != self.client_code.upper()):
                raise RuntimeError("SmartAPI profile does not match the rehearsal account")
            self.session_info = {
                "jwt_token": jwt_token,
                "feed_token": feed_token,
                "refresh_token": refresh_token,
                "client_code": self.client_code,
                "refresh_time": now().isoformat(),
                "profile": profile,
            }
            if persist:
                session_path = Path(SESSION_FILE)
                session_path.parent.mkdir(parents=True, exist_ok=True)
                with session_path.open("w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "schema": "SMARTAPI_SESSION_CACHE_V2",
                            "jwt_token": jwt_token,
                            "feed_token": feed_token,
                            "refresh_token": refresh_token,
                            "client_code": self.client_code,
                            "refresh_time": self.session_info["refresh_time"],
                        },
                        f,
                    )
                logging.info("SmartAPI login successful. Session token saved to %s", SESSION_FILE)
            else:
                logging.info("SmartAPI rehearsal login successful. Session kept in memory.")
            self.session = smartapi
            return self.session_info
        except Exception as e:
            logging.error(f"❌ SmartAPI login failed: {e}")
            raise

    def load_session_from_file(self) -> Optional[dict]:
        """
        Loads session tokens from local file if available.
        """
        if not os.path.exists(SESSION_FILE):
            logging.warning("No session token file found.")
            return None
        if shared_session_required():
            token_data = load_shared_session_bundle(
                SESSION_FILE,
                api_key=self.api_key,
                client_code=self.client_code,
            )
            self.session_info = {
                "schema": SHARED_SESSION_SCHEMA,
                "session_id": token_data["session_id"],
                "jwt_token": token_data["jwt_token"],
                "feed_token": token_data["feed_token"],
                "refresh_token": token_data["refresh_token"],
                "client_code": token_data["client_code"],
                "issued_at": token_data["issued_at"],
                "expires_at": token_data["expires_at"],
            }
        else:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                token_data = json.load(f)
            if token_data.get("schema") == "SMARTAPI_SESSION_CACHE_V2":
                self.session_info = {
                    "jwt_token": token_data.get("jwt_token"),
                    "feed_token": token_data.get("feed_token"),
                    "refresh_token": token_data.get("refresh_token"),
                    "client_code": token_data.get("client_code"),
                    "refresh_time": token_data.get("refresh_time"),
                }
            elif "data" in token_data:
                # Convert Wind format to myQuant format
                self.session_info = {
                    "jwt_token": token_data["data"]["auth_token"],
                    "feed_token": None,
                    "client_code": token_data["data"]["client_id"]
                }
            else:
                self.session_info = token_data
        logging.info(f"Loaded SmartAPI session from file (client {self.session_info.get('client_code')}).")
        return self.session_info

    def is_session_valid(self) -> bool:
        """
        Validate a cached token against the broker profile and account identity.
        """
        if not self.session_info or not self.session_info.get("jwt_token"):
            logging.debug("No cached JWT token found in session_info")
            return False
        token = _rest_access_token(self.session_info['jwt_token'])
        if not token:
            return False

        if self.session_info.get("schema") == SHARED_SESSION_SCHEMA:
            return True
            
        try:
            import requests
            test_url = "https://apiconnect.angelone.in/rest/secure/angelbroking/user/v1/getProfile"
            client = SmartConnect(api_key=self.api_key)
            headers = client.requestHeaders()
            headers['Authorization'] = f'Bearer {token}'
            logging.debug("Testing cached token validity with API call...")
            response = requests.get(test_url, headers=headers, timeout=10, allow_redirects=False)
            payload = response.json()
            data = payload.get('data') if isinstance(payload, dict) else None
            is_valid = (
                response.status_code == 200 and isinstance(payload, dict)
                and payload.get('status') is True and payload.get('errorcode') in (None, '')
                and isinstance(data, dict)
                and str(data.get('clientcode', '')).upper() == self.client_code.upper()
            )
            if is_valid:
                logging.debug("✅ Cached token is VALID (API test passed)")
            else:
                logging.debug(f"Cached token failed broker profile validation (HTTP {response.status_code})")
            return is_valid
        except Exception:
            logging.debug("❌ Token validation failed (exception during API test)")
            return False
    
    def load_session(self) -> Optional[dict]:
        """
        Load and validate session using Wind's robust approach.
        Returns session info if valid, None if invalid/expired.
        """
        session_info = self.load_session_from_file()
        if session_info and self.is_session_valid():
            return session_info
        return None

    def get_smartconnect(self, *, allow_login: bool = True, persist_login: bool = True):
        """
        Public API to get SmartConnect object with valid session.
        ALWAYS checks cached token first to avoid rate limits, even if PIN/TOTP available.
        """
        if self.session is not None:
            logging.info("Reusing existing SmartConnect session (already in memory)")
            return self.session
        
        # ALWAYS check cached token first, regardless of PIN/TOTP availability
        logging.info("Checking for cached session token...")
        cached_session = self.load_session()  # Uses load_session_from_file + is_session_valid
        if cached_session:
            logging.info(f"✅ Cached session token is VALID. Reusing to avoid rate limits (client: {cached_session.get('client_code')})")
            smartapi = SmartConnect(api_key=self.api_key)
            access_token = _rest_access_token(cached_session['jwt_token'])
            if hasattr(smartapi, "setAccessToken"):
                smartapi.setAccessToken(access_token)
            smartapi._authtoken = access_token
            if cached_session.get("refresh_token") and hasattr(
                smartapi, "setRefreshToken"
            ):
                smartapi.setRefreshToken(cached_session["refresh_token"])
            if hasattr(smartapi, "setFeedToken"):
                smartapi.setFeedToken(cached_session["feed_token"])
            smartapi.feed_token = cached_session["feed_token"]
            self.session = smartapi
            return smartapi

        if not allow_login:
            raise RuntimeError(
                "A valid shared SmartAPI session is required; consumer login is disabled"
            )
        
        # Only login if cached session is invalid/expired
        logging.warning("⚠️ Cached session token INVALID or EXPIRED. Generating fresh token...")
        try:
            if persist_login:
                self.login()
            else:
                self.login(persist=False)
            return self.session
        except Exception as e:
            logging.error(f"❌ Fresh login failed: {e}")
            raise

# CLI entry point for manual login and session check
if __name__ == "__main__":
    import getpass
    print("SmartAPI Login Utility for Unified Trading System")
    api_key = input("API Key: ").strip()
    client_code = input("Client Code: ").strip()
    pin = getpass.getpass("PIN: ")
    totp_token = getpass.getpass("TOTP Token: ")
    mgr = SmartAPISessionManager(api_key, client_code, pin, totp_token)
    try:
        info = mgr.login()
        print("Login successful. Session token saved.")
        print(f"Feed Token: {info['feed_token']}")
        print(f"JWT Token: (hidden)")
    except Exception as e:
        print(f"Login failed: {e}")
