"""Read-only Angel One updates. Notifications invalidate; REST confirms state.

No fill ledger, inferred quantity, order submission or automatic login lives here.
One worker coalesces account reads outside the tick thread. A revision fences
reads crossing an update or disconnect, including results waiting in the queue.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import ssl
import threading
import time
from typing import Callable

from myQuant.live.profiles.stream_live import BrokerAccountView
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.utils.clock import now as runtime_now

logger = logging.getLogger(__name__)
ORDER_UPDATE_URL = 'wss://tns.angelone.in/smart-order-update'


@dataclass(frozen=True)
class BrokerUpdateEvent:
    revision: int
    at: datetime
    reason: str
    account: BrokerAccountView | None = None
    capital: CapitalObservation | None = None
    capital_error: bool = False
    connection_epoch: int | None = None
    notification_monotonic: float | None = None
    published_monotonic: float | None = None
    read_started_monotonic: float | None = None


class BrokerOrderUpdates:
    """One socket, one account reader and a separate periodic funds reader.

    Reconnect has a fixed delay and reuses credentials; authentication errors
    never trigger a hidden login. Empty books only count after AB00 and REST.
    The 1.05s minimum gap respects the 1/sec account-book endpoint limits.
    """

    def __init__(self, *, account_id, api_key, session_info, read_account,
                 read_capital, callback: Callable[[BrokerUpdateEvent], None],
                 refresh_interval=30.0, capital_refresh_interval=30.0,
                 socket_factory=None, clock=runtime_now):
        from myQuant.live.login import _rest_access_token
        if socket_factory is None:
            from websocket import WebSocketApp
            socket_factory = WebSocketApp
        self.account_id = str(account_id)
        self._headers = {
            'Authorization': 'Bearer ' + _rest_access_token(session_info['jwt_token']),
            'x-api-key': api_key, 'x-client-code': self.account_id,
            'x-feed-token': session_info['feed_token'],
        }
        self._read_account, self._read_capital = read_account, read_capital
        self._callback, self._socket_factory, self._clock = callback, socket_factory, clock
        self._interval = max(1.05, float(refresh_interval))
        self._capital_interval = max(1.05, float(capital_refresh_interval))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._capital_wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._socket = None
        self._revision = 0
        self._connected = False
        self._connection_epoch = 0
        self._capital_epoch = None
        self._last_capital_read = float('-inf')
        self._pending = False
        self._notification_monotonic = None
        self._last_read = float('-inf')
        self._reading = False
        self._opened_at = None
        self._last_reason = None

    def is_current(self, revision: int) -> bool:
        with self._lock:
            return not self._stop.is_set() and self._connected and revision == self._revision

    def is_connection_current(self, epoch: int) -> bool:
        with self._lock:
            return not self._stop.is_set() and self._connected and epoch == self._connection_epoch

    def _invalidate(self, reason, *, connected=None, order_notification=False):
        # Publish under the same lock as the revision; a queued old result
        # cannot clear a newer disconnect even if ticks precede that event.
        with self._lock:
            if connected is False:
                self._opened_at = None
                if not self._connected and reason == self._last_reason:
                    return
            if connected is not None and connected != self._connected:
                self._connected = connected
                self._connection_epoch += 1
                self._capital_wake.set()
            if order_notification and self._notification_monotonic is None:
                self._notification_monotonic = time.perf_counter()
            elif connected is False:
                self._notification_monotonic = None
            self._last_reason = reason
            self._revision += 1
            self._pending = True
            self._callback(BrokerUpdateEvent(self._revision, self._clock(), reason))
            self._wake.set()

    def request_refresh(self, *, force=False):
        with self._lock:
            if force or (not self._reading and time.monotonic() - self._last_read >= self._interval):
                self._pending = True
                self._wake.set()

    def start(self):
        if self._threads or self._stop.is_set():
            raise RuntimeError('Broker update service cannot be started twice')
        self._invalidate('ORDER_UPDATES_CONNECTING', connected=False)
        for name, target in (('broker-account-reader', self._reader_loop),
                             ('broker-funds-reader', self._capital_loop),
                             ('broker-order-updates', self._socket_loop)):
            thread = threading.Thread(name=name, target=target, daemon=True)
            self._threads.append(thread)
            thread.start()

    def stop(self):
        self._stop.set()
        self._invalidate('ORDER_UPDATES_STOPPED', connected=False)
        if self._socket is not None:
            self._socket.close()
        self._wake.set()
        self._capital_wake.set()
        # SDK reads have their own timeout. Never release an account session
        # while a worker still uses it; the caller can retry cleanup on failure.
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=10)
        if any(t.is_alive() for t in self._threads):
            raise RuntimeError('Broker update worker has not stopped')

    def _on_message(self, ws, message):
        if ws is not self._socket or self._stop.is_set():
            return
        try:
            body = json.loads(message)
            if (not isinstance(body, dict) or body.get('user-id') != self.account_id
                    or str(body.get('status-code')) != '200'
                    or body.get('error-message') not in (None, '')
                    or body.get('order-status') not in {f'AB{i:02}' for i in range(12)}
                    or not isinstance(body.get('orderData'), dict)):
                raise ValueError('Invalid order update envelope')
            initial = body['order-status'] == 'AB00'
            with self._lock:
                if not initial and not self._connected:
                    raise ValueError('Order update before authentication')
            if not initial and not body['orderData'].get('orderid'):
                raise ValueError('Missing broker order identity')
            # Even duplicates/out-of-order messages only request a fresh read.
            # Their status, filledshares and prices never mutate a position.
            self._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', connected=True,
                             order_notification=not initial)
        except (ValueError, TypeError, UnicodeError):
            self._invalidate('ORDER_UPDATE_INVALID', connected=False)
            ws.close()

    def _on_open(self, ws):
        if ws is self._socket:
            if self._stop.is_set():
                ws.close()
                return
            self._opened_at = time.monotonic()

    def _on_error(self, ws, error):
        if ws is self._socket and not self._stop.is_set():
            # Exception text and raw frames can contain authentication material.
            self._invalidate('ORDER_UPDATES_TRANSPORT_ERROR', connected=False)
            ws.close()

    def _on_close(self, ws, *args):
        if ws is self._socket and not self._stop.is_set():
            self._invalidate('ORDER_UPDATES_DISCONNECTED', connected=False)

    def _socket_loop(self):
        import requests
        while not self._stop.is_set():
            self._invalidate('ORDER_UPDATES_CONNECTING', connected=False)
            try:
                ws = self._socket_factory(
                    ORDER_UPDATE_URL, header=self._headers,
                    on_open=self._on_open, on_message=self._on_message, on_error=self._on_error,
                    on_close=self._on_close)
                self._socket = ws
                self._opened_at = None
                if self._stop.is_set():
                    ws.close()
                    break
                ws.run_forever(
                    sslopt={'cert_reqs': ssl.CERT_REQUIRED, 'check_hostname': True,
                            'ca_certs': requests.certs.where()},
                    ping_interval=10, ping_timeout=5)
            except Exception:
                # No automatic session renewal, SDK request logs, or raw errors.
                logger.warning('[BROKER UPDATES] transport failed; entries remain blocked')
            finally:
                self._invalidate('ORDER_UPDATES_DISCONNECTED', connected=False)
            if self._stop.wait(10):
                break

    def _check_auth_timeout(self):
        with self._lock:
            if (self._connected or self._opened_at is None
                    or time.monotonic() - self._opened_at < 10):
                return
            ws = self._socket
            self._invalidate('ORDER_UPDATES_AUTH_TIMEOUT', connected=False)
        # close() can wait on transport I/O; never hold the admission lock here.
        if ws is not None:
            ws.close()

    def _reader_loop(self):
        while not self._stop.is_set():
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            self._check_auth_timeout()
            with self._lock:
                if not self._pending or not self._connected:
                    continue
                wait = max(0, 1.05 - (time.monotonic() - self._last_read))
            if self._stop.wait(wait):
                break
            self._read_once()

    def _read_once(self):
        """Single-worker read; exposed separately for controlled race tests."""
        with self._lock:
            if not self._connected or self._stop.is_set() or not self._pending:
                return
            revision = self._revision
            self._pending = False
            self._reading = True
        started = self._clock()
        account = None
        read_started = time.perf_counter()
        try:
            account = BrokerAccountView.from_response(self._read_account(started))
            if account.account_id != self.account_id or account.as_of != started:
                raise ValueError('Broker account identity/time mismatch')
        except Exception:
            account = None
        with self._lock:
            # Gap from completion also prevents two position calls within 1s
            # when the order call in one cycle takes much longer than another.
            self._last_read = time.monotonic()
            self._reading = False
            if not self.is_current(revision):
                if self._pending:
                    self._wake.set()
                return
            # A newly observed book (or read failure) also supersedes the old
            # view immediately, before this result reaches the engine queue.
            self._revision += 1
            self._callback(BrokerUpdateEvent(
                self._revision, self._clock(),
                'BROKER_ACCOUNT_CONFIRMED' if account is not None else 'BROKER_ACCOUNT_READ_FAILED',
                account=account, notification_monotonic=self._notification_monotonic,
                published_monotonic=time.perf_counter(), read_started_monotonic=read_started))
            self._notification_monotonic = None

    def _capital_loop(self):
        while not self._stop.is_set():
            self._capital_wake.wait(timeout=0.5)
            self._capital_wake.clear()
            self._read_capital_once()

    def _read_capital_once(self):
        with self._lock:
            if not self._connected or self._stop.is_set():
                return
            epoch = self._connection_epoch
            interval = self._capital_interval if self._capital_epoch == epoch else 1.05
            if time.monotonic() - self._last_capital_read < interval:
                return
        started = self._clock()
        capital, failed = None, False
        try:
            capital = self._read_capital(started, force=True)
        except Exception:
            failed = True
        with self._lock:
            self._capital_epoch = epoch
            self._last_capital_read = time.monotonic()
            if self.is_connection_current(epoch):
                self._callback(BrokerUpdateEvent(
                    self._revision, self._clock(), 'BROKER_FUNDS_OBSERVED',
                    capital=capital, capital_error=failed, connection_epoch=epoch))
