"""Offline checks for the read-only Angel One depth diagnostic."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from myQuant.live.angel_policy import IST
from myQuant.live.live_bid import TopOfBook
from myQuant.live.websocket_stream import _resolve_feed_mode
from myQuant.tests.test_execution_contract import contract
from myQuant.tools.verify_market_quotes import (
    FULL_URL, MAX_FULL_READS, MIN_READ_SPACING, FullBook, ProbeError, QuoteCapture,
    StreamBook, _selected_contract, compare_book, parse_full, read_full, run_probe,
)
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults


AT = datetime(2026, 11, 4, 5, 0, tzinfo=timezone.utc)
BOOK = TopOfBook((Decimal('188.00'), 130), (Decimal('188.10'), 195))


class QuoteProbeTests(unittest.TestCase):
    def setUp(self):
        self.contract = contract()

    def payload(self):
        return {'status': True, 'errorcode': '', 'data': {
            'fetched': [{
                'exchange': 'NFO', 'symbolToken': self.contract.token, 'tradingSymbol': self.contract.symbol,
                'exchFeedTime': AT.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'),
                'depth': {'buy': [{'price': 188.00, 'quantity': 130}],
                          'sell': [{'price': 188.10, 'quantity': 195}]},
            }], 'unfetched': [],
        }}

    def test_full_uses_only_the_fixed_read_only_endpoint_and_one_token(self):
        http = Mock()
        http.post.return_value.status_code = 200
        http.post.return_value.json.return_value = self.payload()
        result = read_full(http, {'Authorization': 'fake-token'}, self.contract,
                           clock=lambda: AT, monotonic=Mock(side_effect=(1, 1.125)))
        self.assertEqual((result.exchange_at, result.book, result.round_trip_ms), (AT, BOOK, 125))
        http.post.assert_called_once()
        self.assertEqual(http.post.call_args.args, (FULL_URL,))
        self.assertEqual(http.post.call_args.kwargs['json'],
                         {'mode': 'FULL', 'exchangeTokens': {'NFO': [self.contract.token]}})
        self.assertFalse(http.post.call_args.kwargs['allow_redirects'])
        self.assertEqual(http.post.call_args.kwargs['verify'], requests.certs.where())

    def test_failed_rest_request_and_wrong_identity_have_sanitized_failures(self):
        http = Mock()
        http.post.side_effect = requests.ConnectionError('unexpected header fake-token')
        with self.assertRaisesRegex(ProbeError, '^FULL_HTTPS_FAILED$'):
            read_full(http, {'Authorization': 'fake-token'}, self.contract)
        payload = self.payload()
        payload['data']['fetched'][0]['symbolToken'] = 'other'
        with self.assertRaisesRegex(ProbeError, '^FULL_WRONG_CONTRACT$'):
            parse_full(payload, self.contract)
        payload = self.payload()
        payload['data']['fetched'][0]['depth']['buy'][0]['price'] = 188.01
        with self.assertRaisesRegex(ProbeError, '^FULL_INVALID_DEPTH_OR_TIMESTAMP$'):
            parse_full(payload, self.contract)

    def test_compare_checks_stability_through_the_full_exchange_second(self):
        full = FullBook(AT, AT, AT + timedelta(milliseconds=400), 400, BOOK)
        first = StreamBook(AT, AT, 1, BOOK)
        last = StreamBook(AT + timedelta(seconds=1), AT + timedelta(seconds=1), 1, BOOK)
        changed_book = replace(BOOK, bid=(Decimal('188.00'), 65))
        self.assertEqual(compare_book(full, [first, last])[:2], ('COMPARABLE', 'EXACT_MATCH'))
        self.assertEqual(compare_book(replace(full, book=changed_book), [first, last])[:2],
                         ('DISCREPANT', 'STABLE_BOOK_MISMATCH'))
        middle = replace(first, exchange_at=AT + timedelta(milliseconds=500), book=changed_book)
        self.assertEqual(compare_book(full, [first, middle, last])[:2],
                         ('INCONCLUSIVE', 'BOOK_CHANGED_OR_STREAM_INTERRUPTED'))
        self.assertEqual(compare_book(full, [first, replace(last, generation=2)])[0], 'INCONCLUSIVE')
        self.assertEqual(compare_book(full, [first, last], [(1, AT + timedelta(milliseconds=500))])[1],
                         'INVALID_FRAME_WITHIN_BRACKET')
        self.assertEqual(compare_book(full, [first])[1], 'NO_STREAM_BRACKET')
        self.assertEqual(compare_book(replace(full, exchange_at=AT - timedelta(seconds=5)),
                                      [first, last])[1], 'FULL_TIME_OUTSIDE_REQUEST_WINDOW')

    def test_bounded_capture_reports_comparisons_and_requires_fresh_bid_after_restart(self):
        config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        configure_market_timezone(config['session']['timezone'])
        config['instrument'].update(symbol=self.contract.symbol, token=self.contract.token,
                                    contract_snapshot={'symbol': self.contract.symbol, 'token': self.contract.token})
        elapsed = 0.0
        receipt = lambda: AT + timedelta(seconds=elapsed)
        capture = QuoteCapture(config, self.contract, clock=receipt, exit_quantity=195,
                               monotonic=lambda: elapsed)
        streams = []
        reads = []
        sequence = 0

        def factory(**callbacks):
            stream = Mock()
            stream.thread = None
            stream.start_stream.side_effect = lambda: callbacks['status_callback']('connection_restored', {})
            streams.append((stream, callbacks))
            return stream

        def emit(callbacks):
            nonlocal sequence
            sequence += 1
            milliseconds = int(receipt().timestamp() * 1000)
            raw = {'source': 'BROKER_STREAM', 'instrument_token': self.contract.token,
                   'exchange_timestamp': milliseconds, 'raw_price': 19200, 'raw_volume': sequence,
                   'symbol': self.contract.symbol, 'raw': {
                       'token': self.contract.token, 'exchange_type': 2, 'subscription_mode': 3,
                       'sequence_number': sequence, 'exchange_timestamp': milliseconds,
                       'best_5_buy_data': [{'flag': 1, 'price': 18800, 'quantity': 130}],
                       'best_5_sell_data': [{'flag': 0, 'price': 18810, 'quantity': 195}],
                   }}
            callbacks['on_tick'](raw, self.contract.symbol)

        def sleep(seconds):
            nonlocal elapsed
            for _ in range(int(seconds * 4)):
                elapsed += 0.25
                emit(streams[-1][1])
            elapsed += seconds - int(seconds * 4) / 4

        def get_full():
            reads.append(elapsed)
            at = receipt()
            return FullBook(at, at, at, 0, BOOK)

        report = run_probe(capture, factory, get_full, monotonic=lambda: elapsed, sleep=sleep)
        self.assertEqual(elapsed, 90)
        self.assertLessEqual(len(reads), MAX_FULL_READS)
        self.assertTrue(all(right - left >= MIN_READ_SPACING for left, right in zip(reads, reads[1:])))
        self.assertEqual(len(streams), 2)
        for stream, _callbacks in streams:
            stream.start_stream.assert_called_once()
            stream.stop_stream.assert_called_once()
        self.assertEqual(report['result'], 'COMPARABLE')
        self.assertTrue(all(report['controlled_reconnect'].values()))
        self.assertGreaterEqual(report['counts']['COMPARABLE'], 5)
        self.assertEqual(report['stream']['older_than_limit'], 0)
        self.assertEqual(report['stream']['max_receipt_gap_ms'], 250.0)
        self.assertEqual(report['stream']['exit_quantity'], 195)
        self.assertEqual(report['stream']['fresh_bid_samples'], report['stream']['samples'])
        self.assertEqual(report['stream']['fresh_bid_covering_exit_samples'], 0)
        self.assertEqual(report['reconnect_to_first_fresh_bid_ms'], 250.0)
        self.assertEqual(report['contract']['lot_size'], 65)
        self.assertEqual(len(report['comparisons'][0]['stream_evidence']), 2)
        self.assertNotIn('Authorization', json.dumps(report))

        # A callback queued by the replaced socket cannot mutate the final capture.
        before = len(capture.samples)
        emit(streams[0][1])
        self.assertEqual(len(capture.samples), before)

    def test_exact_contract_is_loaded_from_local_master_and_expired_selection_is_rejected(self):
        with TemporaryDirectory() as directory:
            master = Path(directory) / 'master.json'
            row = {
                'symbol': self.contract.symbol, 'token': self.contract.token, 'exch_seg': 'NFO',
                'instrumenttype': 'OPTIDX', 'lotsize': '65', 'tick_size': '5.0',
                'expiry': '10NOV2026',
            }
            master.write_text(json.dumps([row]), encoding='utf-8')
            os.utime(master, (AT.timestamp(), AT.timestamp()))
            with patch('myQuant.tools.verify_market_quotes.utc_now', return_value=AT):
                config, snapshot = _selected_contract(self.contract.symbol, self.contract.token, master)
                self.assertEqual((snapshot.symbol, snapshot.token, snapshot.tick_size),
                                 (self.contract.symbol, self.contract.token, 0.05))
                self.assertEqual(_resolve_feed_mode(config['data_source']['feed_type']), 3)
                with self.assertRaisesRegex(ValueError, 'not present'):
                    _selected_contract(self.contract.symbol, '99999', master)
            after = AT + timedelta(days=7)
            os.utime(master, (after.timestamp(), after.timestamp()))
            with patch('myQuant.tools.verify_market_quotes.utc_now', return_value=after):
                with self.assertRaisesRegex(ProbeError, 'SELECT_AN_UNEXPIRED_NFO_NIFTY_OPTION'):
                    _selected_contract(self.contract.symbol, self.contract.token, master)

    def test_429_is_reported_without_requesting_full_or_reconnecting(self):
        config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        capture = QuoteCapture(config, self.contract, clock=lambda: AT)
        self.assertEqual(capture.exit_quantity, self.contract.lot_size)
        with self.assertRaisesRegex(ProbeError, '^EXIT_QUANTITY_MUST_BE_WHOLE_LOTS$'):
            QuoteCapture(config, self.contract, exit_quantity=66)
        stream = Mock(thread=None)
        get_full = Mock()

        def factory(**callbacks):
            stream.start_stream.side_effect = lambda: callbacks['error_callback'](
                'Market-data HTTP 429. Broker example body may be private.'
            )
            return stream

        report = run_probe(capture, factory, get_full, monotonic=lambda: 0, sleep=Mock())
        self.assertEqual((report['result'], report['failure'], report['full_requests']),
                         ('BLOCKED', 'STREAM_HTTP_429_CONNECTION_LIMIT', 0))
        self.assertNotIn('private', json.dumps(report))
        self.assertIsNone(report['controlled_reconnect'])
        get_full.assert_not_called()
        stream.start_stream.assert_called_once()
        stream.stop_stream.assert_called_once()

    def test_full_failure_stops_without_retries(self):
        config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        capture = QuoteCapture(config, self.contract, clock=lambda: AT)
        stream = Mock()
        stream.thread = None
        get_full = Mock(side_effect=ProbeError('FULL_HTTP_403'))
        sleeper = Mock()
        report = run_probe(capture, Mock(return_value=stream), get_full,
                           monotonic=lambda: 0, sleep=sleeper)
        self.assertEqual((report['result'], report['failure'], report['full_requests']),
                         ('BLOCKED', 'FULL_HTTP_403', 1))
        get_full.assert_called_once()
        sleeper.assert_called_once()
        stream.stop_stream.assert_called_once()
