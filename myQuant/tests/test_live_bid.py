"""Exercise the installed SmartAPI binary parser and the live engine offline."""
from dataclasses import replace
from datetime import time, timedelta
from decimal import Decimal
import json
import ssl
import struct
import unittest
from unittest.mock import Mock, patch

from SmartApi.smartWebSocketV2 import SmartWebSocketV2

from myQuant.core.tick_gate import TickClassifier
from myQuant.live.broker_adapter import BrokerAdapter
from myQuant.live.profiles.stream_live import BrokerExecutorNotEnabled
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.live.websocket_stream import WebSocketTickStreamer
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture
from myQuant.utils.contract_snapshot import parse_contract_snapshot


class LiveBidTests(LiveSellFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        trader = self.trader
        trader.contract_snapshot = parse_contract_snapshot(trader.config)
        trader.tick_classifier = TickClassifier(trader.config)
        trader.source.connection_generation = 1
        trader._run_start_time = self.at
        trader._shutdown_requested = False
        trader.active_position_id = None
        trader._resolve_tick_actions = Mock()
        trader.strategy.get_entry_readiness.return_value = (True, ())
        trader.strategy.get_effective_session_times.return_value = (time(9, 15), time(15, 25))
        trader.strategy.evaluate_tick.return_value = None
        trader._attach_live_risk(self.contract)
        self.stream = WebSocketTickStreamer(
            api_key='mock', client_code='CLIENT', feed_token='mock', auth_token='mock',
            symbol_tokens=[dict(symbol=self.contract.symbol, token=self.contract.token, exchange='NFO')],
            feed_type=trader.config['data_source']['feed_type'], on_tick=trader._enqueue_raw_tick_event,
        )
        # Use the actual parser and skip SDK initialization, login and transport.
        self.stream.ws = object.__new__(SmartWebSocketV2)
        self.market_socket = self.stream.ws.wsapp = Mock()
        self.broker_adapter = BrokerAdapter.__new__(BrokerAdapter)
        self.broker_adapter.params = trader.config
        self.broker_adapter.connection_event_callback = trader._enqueue_connection_event
        self.stream.status_callback = self.broker_adapter._on_websocket_status
        self.connection('SUBSCRIBED', 1)
        self.funds.side_effect = lambda now, **kwargs: CapitalObservation(Decimal('30000'), now)
        self.service._read_capital_once()
        self.drain()

    def connection(self, status, generation):
        self.trader.source.connection_generation = generation
        self.broker_adapter.connection_generation = generation
        self.trader._enqueue_connection_event(status, {'connection_generation': generation})
        self.drain()

    def book(self, *, bid=18800, quantity=130, ask=19300, sequence=1, exchange_type=2,
             token=None, timestamp=None, buy_flag=1):
        timestamp = int(self.at.timestamp() * 1000) if timestamp is None else timestamp
        packet = bytearray(379)
        struct.pack_into('<BB25sqqq', packet, 0, 3, exchange_type,
                         (token or self.contract.token).encode(), sequence, timestamp, 19200)
        struct.pack_into('<q', packet, 67, 2000)
        # Buy and sell rows in the published wire order, padded with zero-depth levels.
        buys = [(buy_flag, quantity, bid), (1, 65, bid - 100)] if quantity else []
        sells = [(0, 650, ask)]
        rows = buys + [(1, 0, 0)] * (5 - len(buys)) + sells + [(0, 0, 0)] * (5 - len(sells))
        for index, row in enumerate(rows):
            struct.pack_into('<HqqH', packet, 147 + 20 * index, *row, int(row[1] > 0))
        return bytes(packet)

    def tick(self, packet=None, *, socket=None, **fields):
        socket = self.market_socket if socket is None else socket
        if packet is None:
            self.stream._on_snap_quote_frame(socket, self.book(**fields), 2, True)
        else:
            self.stream._on_data(socket, packet)
        self.drain()

    @property
    def status(self):
        return self.trader.position_manager.daily_risk_status

    @property
    def health_reason(self):
        return self.trader.feed_health_monitor.get_snapshot().live_bid_reason

    def test_live_mode_subscribes_once_to_snap_quote_for_the_selected_option(self):
        self.stream.status_callback = None
        self.stream._on_open(self.market_socket)
        payload = self.market_socket.send.call_args.args[0]
        self.market_socket.send.assert_called_once()
        self.assertEqual(json.loads(payload)['params'], {
            'mode': 3, 'tokenList': [{'exchangeType': 2, 'tokens': [self.contract.token]}],
        })

    def test_binary_sdk_bid_updates_risk_with_unchanged_ltp_and_no_extra_reads(self):
        self.assertEqual(self.status['original_limit'], 1500)
        self.place_entry()
        reads = (self.read.call_count, self.funds.call_count)
        message = self.stream.ws._parse_binary_data(self.book(bid=19200))
        self.assertEqual((message['best_5_buy_data'][0]['flag'], message['best_5_buy_data'][0]['price']),
                         (1, 19200))
        self.assertEqual((message['best_5_sell_data'][0]['flag'], message['best_5_sell_data'][0]['price']),
                         (0, 19300))
        self.tick(message)
        self.assertEqual(self.status['open_loss'], 1040)
        self.assertFalse(self.status['paused'])
        self.tick(bid=18800, sequence=2)
        self.assertEqual(self.trader.last_price, 192)
        self.assertEqual((self.status['open_loss'], self.status['assessed_pnl']), (1560, -1595.32))
        self.assertTrue(self.status['paused'] and self.status['warning'])
        self.assertTrue(self.journal.state['daily_risk']['warning'])
        self.assertEqual(self.health_reason, 'LIVE_BID_READY')
        self.assertEqual((self.read.call_count, self.funds.call_count), reads)
        self.sdk.assert_not_called()

    def test_late_tick_reports_transport_hops_once_per_burst(self):
        adapter = self.broker_adapter
        adapter._connection_subscribed = True
        adapter._broker_tick_count = 0
        adapter.tick_logging_enabled = True
        adapter.tick_writer = Mock()
        adapter.on_tick_callback = self.trader._enqueue_raw_tick_event
        self.stream.on_tick = adapter._handle_websocket_tick

        def send(sequence, age):
            exchange_at = self.at - timedelta(seconds=age)
            start_ns = sequence * 1_000_000_000
            with patch('time.perf_counter_ns',
                       side_effect=(start_ns, start_ns + 200_000_000, start_ns + 500_000_000)):
                self.tick(sequence=sequence, timestamp=int(exchange_at.timestamp() * 1000))

        with patch('myQuant.live.trader.logger.warning') as warn:
            send(1, 26)
            send(2, 25)
            send(3, 0)
            self.at += timedelta(seconds=27)
            send(4, 26)

        reports = [call.args[0] % call.args[1:] for call in warn.call_args_list
                   if call.args[0].startswith('[LATE MARKET TICK]')]
        self.assertEqual(len(reports), 2)
        self.assertIn('sequence=1 ', reports[0])
        self.assertIn('sequence=4 ', reports[1])
        self.assertIn('exchange_to_callback_ms=25500.000', reports[0])
        self.assertIn('callback_to_queue_ms=200.000', reports[0])
        self.assertIn('queue_to_engine_ms=300.000', reports[0])
        self.assertIn('exchange_to_engine_ms=26000.000', reports[0])
        self.assertEqual(adapter.tick_writer.writerow.call_count, 4)
        self.assertEqual(self.health_reason, 'LIVE_BID_STALE')
        self.sdk.assert_not_called()

    def test_malformed_or_wrong_contract_tick_leaves_last_good_bid_within_age_budget(self):
        self.place_entry()
        self.tick()
        for book, reason in (
            ({'bid': 18901}, 'LIVE_BID_MALFORMED_BOOK'),
            ({'bid': 19400}, 'LIVE_BID_MALFORMED_BOOK'),
            ({'buy_flag': 0}, 'LIVE_BID_MALFORMED_BOOK'),
            ({'token': '65432'}, 'LIVE_BID_WRONG_CONTRACT'),
            ({'exchange_type': 1}, 'LIVE_BID_WRONG_CONTRACT'),
            ({'timestamp': (2**63) - 1}, 'LIVE_BID_INVALID_TIME_OR_SEQUENCE'),
        ):
            with self.subTest(book=book):
                self.tick(sequence=2, **book)
                self.assertEqual(self.health_reason, reason)
                self.assertEqual(self.status['open_loss'], 1560)
        self.assertGreater(self.trader.strategy.observe_classified_tick.call_count, 1)
        self.at += timedelta(seconds=2)
        self.trader._refresh_daily_risk(self.at, True)
        self.assertTrue(self.status['valuation_trusted'])
        self.at += timedelta(milliseconds=1)
        self.trader._refresh_daily_risk(self.at, True)
        self.assertEqual(self.health_reason, 'LIVE_BID_STALE')
        self.assertFalse(self.status['valuation_trusted'])
        self.assertTrue(self.status['warning'])
        self.tick(bid=19000, sequence=3)
        self.assertTrue(self.status['valuation_trusted'])
        self.assertEqual(self.health_reason, 'LIVE_BID_READY')

    def test_thin_and_empty_books_take_effect_and_older_sequence_cannot_restore_bid(self):
        self.place_entry()
        self.tick()
        self.tick(quantity=65, sequence=2)
        self.assertFalse(self.status['valuation_trusted'])
        self.assertTrue(self.status['warning'])
        self.tick(quantity=0, sequence=3)
        self.assertEqual(self.health_reason, 'LIVE_BID_EMPTY')
        self.tick(quantity=130, sequence=2)
        self.assertEqual(self.health_reason, 'LIVE_BID_OUT_OF_ORDER')
        self.assertFalse(self.status['valuation_trusted'])
        self.tick(quantity=130, sequence=4)
        self.assertTrue(self.status['valuation_trusted'])

    def test_truncated_frame_is_reported_without_evaluating_a_phantom_strategy_tick(self):
        self.place_entry()
        self.tick()
        before = self.trader.strategy.observe_classified_tick.call_count
        self.stream._on_snap_quote_frame(self.market_socket, self.book()[:-1], 2, True)
        self.drain()
        self.assertEqual(self.trader.strategy.observe_classified_tick.call_count, before)
        self.assertEqual(self.health_reason, 'LIVE_BID_INVALID_FRAME')
        self.assertTrue(self.status['valuation_trusted'])
        self.tick(sequence=2)
        self.assertEqual(self.health_reason, 'LIVE_BID_READY')

    def test_disconnect_and_retired_socket_cannot_supply_a_bid(self):
        self.place_entry()
        self.tick()
        retired = self.market_socket
        self.connection('DISCONNECTED', 2)
        self.assertFalse(self.status['valuation_trusted'])
        self.connection('SUBSCRIBED', 2)
        self.market_socket = self.stream.ws.wsapp = Mock()
        before = self.trader._engine_tick_count
        self.tick(socket=retired, sequence=2)
        self.assertEqual(self.trader._engine_tick_count, before)
        self.assertEqual(self.health_reason, 'LIVE_BID_AWAITING_BOOK')

        # Also reject a packet already queued before the generation changed.
        self.trader._enqueue_raw_tick_event(dict(
            source='BROKER_STREAM', raw_price=19200, symbol=self.contract.symbol,
            connection_generation=1), self.contract.symbol)
        self.drain()
        self.assertFalse(self.status['valuation_trusted'])
        self.tick(sequence=1)
        self.assertTrue(self.status['valuation_trusted'])
        self.assertTrue(self.status['warning'])

    def test_live_risk_requires_snap_quote_and_the_verified_contract(self):
        with self.assertRaisesRegex(ValueError, 'must match the verified stream contract'):
            self.trader._attach_live_risk(replace(self.contract, token='another'))
        self.trader.config['data_source']['feed_type'] = 'QUOTE'
        with self.assertRaisesRegex(ValueError, 'Angel One SnapQuote subscription'):
            self.trader._attach_live_risk(self.contract)
        with self.assertRaisesRegex(RuntimeError, 'execution remains intentionally locked'):
            BrokerExecutorNotEnabled().preflight()

    def test_market_tls_failure_invalidates_bid_without_clearing_daily_warning(self):
        self.place_entry()
        self.tick()
        self.assertTrue(self.status['valuation_trusted'] and self.status['warning'])

        adapter = self.broker_adapter
        adapter.gui_notification_callback = Mock()
        adapter.stop_session = Mock()
        self.stream.error_callback = adapter.on_ws_fatal_error
        self.stream.running = True
        transport = Mock()
        transport.connect.side_effect = ssl.SSLCertVerificationError('fixture certificate mismatch')
        with patch('myQuant.live.websocket_stream.WebSocket', return_value=transport):
            self.stream._run_verified_market_socket(self.stream.ws)
        self.trader.source.connection_generation = adapter.connection_generation
        self.drain()

        transport.send.assert_not_called()
        self.assertEqual(self.health_reason, 'LIVE_BID_DISCONNECTED')
        self.assertFalse(self.status['valuation_trusted'])
        self.assertTrue(self.status['warning'] and self.status['paused'])
        self.assertTrue(self.journal.state['daily_risk']['warning'])
        self.assertTrue(self.stream._stop_requested)
        adapter.stop_session.assert_called_once_with('Angel One market-data TLS certificate verification failed')
