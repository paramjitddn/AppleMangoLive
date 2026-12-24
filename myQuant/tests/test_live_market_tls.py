"""Test the live market socket against local TLS peers and simulated reconnects."""
from base64 import b64encode
from hashlib import sha1
import json
from pathlib import Path
import socket
import ssl
import struct
import threading
import unittest
from unittest.mock import Mock, patch

import requests
from websocket import ABNF, WebSocket

from myQuant.live import websocket_stream as market


FIXTURES = Path(__file__).parent / 'fixtures'
TEST_CA = FIXTURES / 'market_tls_test_ca.pem'
TEST_SERVER_CERT = FIXTURES / 'market_tls_test_server.pem'
TEST_HOST = 'market-data.test'
WEBSOCKET_MAGIC = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class LiveMarketTlsTests(unittest.TestCase):
    def setUp(self):
        self.on_tick = Mock()
        self.on_error = Mock()
        self.on_status = Mock()
        self.stream = market.WebSocketTickStreamer(
            api_key='fixture-key', client_code='TEST', feed_token='fixture-feed',
            auth_token='fixture-auth', symbol_tokens=[{
                'symbol': 'NIFTY_TEST', 'token': '12345', 'exchange': 'NFO',
            }], feed_type='SNAP_QUOTE', on_tick=self.on_tick, error_callback=self.on_error,
            status_callback=self.on_status, run_profile='STREAM_LIVE',
        )

    def sdk(self, **_kwargs):
        # Use actual SDK subscription and parsing with no SDK log setup.
        sdk = object.__new__(market.SmartWebSocketV2)
        sdk.input_request_dict = {}
        sdk.connect = Mock()
        return sdk

    def local_attempt(self, hostname, ca, *, redirect=False):
        """Use the installed WebSocket client with a real TLS handshake over a socketpair."""
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(TEST_SERVER_CERT)
        observed = {}
        client, server = socket.socketpair()
        client.settimeout(3)
        server.settimeout(3)

        def serve():
            try:
                with server_tls.wrap_socket(server, server_side=True) as tls:
                    raw = b''
                    while not raw.endswith(b'\r\n\r\n'):
                        data = tls.recv(4096)
                        if not data:
                            return
                        raw += data
                    observed['upgrade_request'] = True
                    if redirect:
                        tls.sendall(b'HTTP/1.1 302 Found\r\nLocation: ws://untrusted.test/feed\r\n\r\n')
                        return
                    headers = dict(line.split(b': ', 1) for line in raw.split(b'\r\n')[1:] if b': ' in line)
                    key = next(value for field, value in headers.items() if field.lower() == b'sec-websocket-key')
                    accept = b64encode(sha1(key + WEBSOCKET_MAGIC).digest())
                    tls.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                                b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
                    peer = WebSocket()
                    peer.sock = tls
                    peer.connected = True
                    observed['subscription'] = json.loads(peer.recv())
                    snap_quote = bytearray(379)
                    struct.pack_into('<BB25sqqq', snap_quote, 0, 3, 2, b'12345', 1, 1796191200000, 19200)
                    for index in range(5):  # Remaining levels on both sides are empty.
                        struct.pack_into('<HqqH', snap_quote, 147 + 20 * index, 1, 0, 0, 0)
                    struct.pack_into('<HqqH', snap_quote, 147, 1, 130, 18800, 1)
                    frame = ABNF.create_frame(bytes(snap_quote), ABNF.OPCODE_BINARY)
                    frame.mask_value = 0
                    tls.sendall(frame.format())
                    tls.sendall(b'\x88\x02\x03\xe8')  # Unmasked normal server close.
                    # The server initiated the close. recv_data() would send a
                    # second close after the client acknowledged and disconnected.
                    reply = peer.recv_frame()
                    observed['close_reply'] = (reply.opcode, reply.data)
            except (ssl.SSLError, ConnectionResetError) as error:
                # Windows may close the local peer before its TLS alert is read.
                observed['server_tls_error'] = type(error).__name__
            except Exception as error:
                observed['server_error'] = error
            finally:
                server.close()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.stream.running = True
        self.stream.ws = self.sdk()
        self.stream.ws._on_data = self.stream._on_snap_quote_frame
        self.stream._on_close = Mock()
        try:
            with (
                patch.object(market, '_MARKET_DATA_URL', f'wss://{hostname}/smart-stream'),
                patch.object(requests.certs, 'where', return_value=str(ca)),
                patch('websocket._http._get_addrinfo_list', return_value=(('test socket',), False, None)),
                patch('websocket._http._open_socket', return_value=client) as open_socket,
            ):
                self.stream._run_verified_market_socket(self.stream.ws)
                open_socket.assert_called_once()
        finally:
            client.close()
            worker.join(timeout=4)
        self.assertFalse(worker.is_alive())
        self.assertNotIn('server_error', observed)
        self.stream.ws.connect.assert_not_called()
        return observed

    def test_real_tls_matching_hostname_subscribes_once(self):
        result = self.local_attempt(TEST_HOST, TEST_CA)
        self.assertEqual(result['close_reply'], (ABNF.OPCODE_CLOSE, struct.pack('!H', 1000)))
        self.assertEqual(result['subscription']['params'], {
            'mode': 3, 'tokenList': [{'exchangeType': 2, 'tokens': ['12345']}],
        })
        self.on_error.assert_not_called()
        self.on_status.assert_called_once()
        self.assertEqual(self.on_status.call_args.args[0], 'connection_restored')
        self.on_tick.assert_called_once()
        tick = self.on_tick.call_args.args[0]
        self.assertEqual(tick['raw_price'], 19200)
        self.assertEqual(tick['raw']['best_5_buy_data'][0]['price'], 18800)

    def test_real_tls_wrong_hostname_is_rejected_before_websocket_upgrade(self):
        with self.assertLogs(market.logger, level='ERROR') as logs:
            result = self.local_attempt('wrong-market-data.test', TEST_CA)
        self.assertIn('server_tls_error', result)
        self.assertNotIn('upgrade_request', result)
        self.assertIn('TLS certificate verification failed', ' '.join(logs.output))
        self.assertNotIn('fixture-auth', ' '.join(logs.output))
        self.on_error.assert_called_once_with(market._MARKET_TLS_FAILURE)
        self.on_status.assert_not_called()
        self.stream._on_close.assert_not_called()
        self.assertTrue(self.stream._stop_requested)

    def test_real_tls_untrusted_ca_is_rejected_before_websocket_upgrade(self):
        result = self.local_attempt(TEST_HOST, requests.certs.where())
        self.assertIn('server_tls_error', result)
        self.assertNotIn('upgrade_request', result)
        self.on_error.assert_called_once_with(market._MARKET_TLS_FAILURE)
        self.on_tick.assert_not_called()

    def test_redirect_is_rejected_without_a_follow_up_connection(self):
        result = self.local_attempt(TEST_HOST, TEST_CA, redirect=True)
        self.assertTrue(result['upgrade_request'])
        self.assertNotIn('subscription', result)
        self.on_status.assert_not_called()
        self.stream._on_close.assert_called_once()

    def test_live_reconnect_uses_same_tls_policy_and_one_subscription_per_attempt(self):
        scheduled = []

        def capture_worker(*, target, args=(), **_kwargs):
            result = Mock()
            result.start.side_effect = lambda: scheduled.append(lambda: target(*args))
            return result

        original_sdk_factory = self.sdk
        sdk_instances = [original_sdk_factory(), original_sdk_factory()]
        transports = [Mock(), Mock()]
        for transport in transports:
            transport.getstatus.return_value = 101
            transport.recv_data.return_value = (ABNF.OPCODE_CLOSE, b'')
        with (
            patch.object(market, 'SmartWebSocketV2', side_effect=sdk_instances),
            patch.object(market, 'WebSocket', side_effect=transports) as factory,
            patch.object(market.threading, 'Thread', side_effect=capture_worker),
            patch.object(market.time, 'sleep'),
        ):
            self.stream.start_stream()
            scheduled.pop(0)()  # First verified attempt closes and queues a retry.
            scheduled.pop(0)()  # The delayed retry schedules a fresh connection.
            scheduled.pop(0)()  # The new attempt uses the same verification settings.
            self.stream.stop_stream()
            scheduled.pop(0)()  # Intentional stop cancels the pending retry.
        self.assertEqual(factory.call_count, 2)
        for call in factory.call_args_list:
            self.assertEqual(call.kwargs['sslopt'], {
                'cert_reqs': ssl.CERT_REQUIRED,
                'check_hostname': True,
                'ca_certs': requests.certs.where(),
            })
        for sdk, transport in zip(sdk_instances, transports):
            sdk.connect.assert_not_called()
            transport.connect.assert_called_once()
            self.assertEqual(transport.connect.call_args.args, (market._MARKET_DATA_URL,))
            self.assertEqual(transport.connect.call_args.kwargs['redirect_limit'], 0)
            transport.send.assert_called_once()
        self.assertFalse(scheduled)
        self.on_error.assert_not_called()

    def test_paper_connection_limit_reports_429_and_stops_without_retry(self):
        self.stream = market.WebSocketTickStreamer(
            api_key='fixture-key', client_code='TEST', feed_token='fixture-feed',
            auth_token='fixture-auth', symbol_tokens=self.stream.symbol_tokens,
            feed_type='SNAP_QUOTE', on_tick=self.on_tick, error_callback=self.on_error,
            status_callback=self.on_status, run_profile='STREAM_PAPER',
        )
        sdk = self.sdk()
        transport = Mock()
        transport.connect.side_effect = market.WebSocketBadStatusException(
            'Handshake rejected', 429, resp_body=b'Raw broker body is omitted',
        )
        with (patch.object(market, 'SmartWebSocketV2', return_value=sdk),
              patch.object(market, 'WebSocket', return_value=transport) as factory,
              self.assertLogs(market.logger, 'ERROR') as logs):
            self.stream.start_stream()
            self.stream.thread.join(timeout=3)
            self.stream.start_stream()
        self.assertFalse(self.stream.thread.is_alive())
        factory.assert_called_once()
        transport.connect.assert_called_once()
        transport.shutdown.assert_called_once()
        sdk.connect.assert_not_called()
        self.on_error.assert_called_once_with(market._MARKET_CONNECTION_LIMIT)
        self.on_status.assert_not_called()
        self.on_tick.assert_not_called()
        self.assertIn('HTTP 429', logs.output[0])
        self.assertNotIn('Raw broker body', logs.output[0])

    def test_verified_receiver_preserves_sdk_heartbeat(self):
        sdk = self.stream.ws = self.sdk()
        transport = Mock()
        transport.recv_data.return_value = (ABNF.OPCODE_CLOSE, b'')
        with patch.object(market.time, 'monotonic', side_effect=(0, sdk.HEART_BEAT_INTERVAL)):
            self.stream._receive_verified_frames(sdk, transport)
        transport.ping.assert_called_once()
        transport.settimeout.assert_called_once_with(sdk.HEART_BEAT_INTERVAL)
