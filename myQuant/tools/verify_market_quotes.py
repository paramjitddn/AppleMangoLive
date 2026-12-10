"""Bounded, read-only comparison of Angel One SnapQuote and FULL depth."""
from __future__ import annotations

import argparse
from collections import Counter, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from ipaddress import ip_address
import json
from math import ceil
from pathlib import Path
import re
from threading import Lock
import time

import requests
from urllib3.util import Timeout

from myQuant.core.tick_gate import TickClassifier
from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import decimal_value
from myQuant.live.live_bid import LiveBid, TopOfBook
from myQuant.utils.trading_scope import is_nifty_symbol


FULL_URL = 'https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote/'
WINDOW_SECONDS = 90
MIN_READ_SPACING = 6
MAX_FULL_READS = 15
MIN_STABLE_MATCHES = 5


class ProbeError(RuntimeError):
    """A safe, locally authored diagnostic failure."""


@dataclass(frozen=True)
class StreamBook:
    exchange_at: datetime
    received_at: datetime
    generation: int
    book: TopOfBook | None


@dataclass(frozen=True)
class FullBook:
    exchange_at: datetime
    requested_at: datetime
    received_at: datetime
    round_trip_ms: float
    book: TopOfBook


def utc_now():
    return datetime.now(timezone.utc)


def _rest_levels(rows, tick_size):
    if not isinstance(rows, list) or len(rows) > 5:
        raise ValueError('Invalid FULL depth levels')
    levels = {}
    for row in rows:
        quantity = row['quantity']
        price = decimal_value(row['price'], 'FULL price')
        if type(quantity) is not int or quantity < 0:
            raise ValueError('Invalid FULL quantity')
        if not quantity:
            continue
        if not price or price % tick_size or price in levels:
            raise ValueError('Invalid FULL price level')
        levels[price] = quantity
    return levels


def parse_full(payload, contract):
    if (not isinstance(payload, dict) or payload.get('status') is not True
            or payload.get('errorcode') not in (None, '')):
        raise ProbeError('FULL_BROKER_REJECTED')
    try:
        data = payload['data']
        rows = data['fetched']
        if data.get('unfetched') or not isinstance(rows, list) or len(rows) != 1:
            raise ValueError('Expected one fetched contract')
        row = rows[0]
        if (row['exchange'], str(row['symbolToken']), row['tradingSymbol']) != (
            contract.exchange, contract.token, contract.symbol
        ):
            raise ProbeError('FULL_WRONG_CONTRACT')
        exchange_at = datetime.strptime(row['exchFeedTime'], '%d-%b-%Y %H:%M:%S').replace(tzinfo=IST)
        tick_size = Decimal(str(contract.tick_size))
        bids = _rest_levels(row['depth']['buy'], tick_size)
        asks = _rest_levels(row['depth']['sell'], tick_size)
        bid, ask = max(bids, default=None), min(asks, default=None)
        if bid is not None and ask is not None and bid > ask:
            raise ValueError('Crossed FULL book')
        return exchange_at, TopOfBook((bid, bids[bid]) if bid is not None else None,
                                      (ask, asks[ask]) if ask is not None else None)
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        raise ProbeError('FULL_INVALID_DEPTH_OR_TIMESTAMP') from None


def read_full(http, headers, contract, *, clock=utc_now, monotonic=time.monotonic):
    requested_at = clock()
    start = monotonic()
    try:
        response = http.post(
            FULL_URL, headers=headers,
            json={'mode': 'FULL', 'exchangeTokens': {'NFO': [contract.token]}},
            timeout=Timeout(total=5, connect=3, read=3),
            verify=requests.certs.where(), allow_redirects=False,
        )
    except requests.RequestException:
        raise ProbeError('FULL_HTTPS_FAILED') from None
    received_at = clock()
    elapsed_ms = round((monotonic() - start) * 1000, 3)
    if response.status_code != 200:
        raise ProbeError(f'FULL_HTTP_{response.status_code}')
    try:
        payload = response.json()
    except ValueError:
        raise ProbeError('FULL_INVALID_JSON') from None
    exchange_at, book = parse_full(payload, contract)
    return FullBook(exchange_at, requested_at, received_at, elapsed_ms, book)


def compare_book(full, stream, invalid_frames=()):
    """Compare only if a stable, usable book brackets the entire REST feed second."""
    start = full.exchange_at
    end = start + timedelta(seconds=1)
    if end <= full.requested_at - timedelta(seconds=2) or start > full.received_at:
        return 'INCONCLUSIVE', 'FULL_TIME_OUTSIDE_REQUEST_WINDOW', ()
    before = [sample for sample in stream if start - timedelta(seconds=1) <= sample.exchange_at <= start]
    after = [sample for sample in stream if end <= sample.exchange_at <= end + timedelta(seconds=1)]
    if not before or not after:
        return 'INCONCLUSIVE', 'NO_STREAM_BRACKET', ()
    left = max(before, key=lambda row: row.exchange_at)
    right = min(after, key=lambda row: row.exchange_at)
    bracket = [row for row in stream if left.exchange_at <= row.exchange_at <= right.exchange_at]
    if (left.book is None or not left.book.bid or not left.book.ask
            or not full.book.bid or not full.book.ask):
        return 'INCONCLUSIVE', 'INCOMPLETE_BOOK', (left, right)
    changed = next((row for row in bracket if row.generation != left.generation or row.book != left.book), None)
    if changed is not None:
        return 'INCONCLUSIVE', 'BOOK_CHANGED_OR_STREAM_INTERRUPTED', (left, changed, right)
    if any(generation == left.generation and left.received_at <= at <= right.received_at
           for generation, at in invalid_frames):
        return 'INCONCLUSIVE', 'INVALID_FRAME_WITHIN_BRACKET', (left, right)
    if full.book != left.book:
        return 'DISCREPANT', 'STABLE_BOOK_MISMATCH', (left, right)
    return 'COMPARABLE', 'EXACT_MATCH', (left, right)


class QuoteCapture:
    def __init__(self, config, contract, clock=utc_now, *, exit_quantity=None, monotonic=time.monotonic):
        self.exit_quantity = contract.lot_size if exit_quantity is None else exit_quantity
        if (type(self.exit_quantity) is not int or self.exit_quantity <= 0
                or self.exit_quantity % contract.lot_size):
            raise ProbeError('EXIT_QUANTITY_MUST_BE_WHOLE_LOTS')
        self.clock = clock
        self.monotonic = monotonic
        self.classifier = TickClassifier(config)
        self.bid = LiveBid(contract, config['feed_health']['live_bid_max_age_sec'])
        self.lock = Lock()
        self.owner = 0
        self.generation = 0
        self.samples = deque(maxlen=50_000)
        self.age_ms = deque(maxlen=50_000)
        self.invalid_frames = deque(maxlen=50_000)
        self.rejections = Counter()
        self.reconnect = None
        self.reconnect_started = None
        self.reconnect_fresh_bid_ms = None
        self.failure = None
        self.overflow = False
        self.last_receipt = None
        self.max_gap_ms = 0.0

    def record_live_bid_status(self, _reason):
        pass  # The report collects depth health directly from LiveBid.

    def new_stream(self, factory, *, reconnect=False):
        with self.lock:
            if reconnect:
                self.reconnect_started = self.monotonic()
                at = self.clock()
                had_bid = self.bid.current(at, self.generation, self) is not None
                self.bid.connection_changed('DISCONNECTED', self.generation)
                self.reconnect = {
                    'had_fresh_bid_before': had_bid,
                    'cleared_before_new_book': self.bid.current(at, self.generation, self) is None,
                    'received_fresh_bid_after': False,
                }
            self.owner += 1
            owner = self.owner
            self.last_receipt = None
        return factory(
            on_tick=lambda raw, _symbol: self.on_tick(owner, raw),
            status_callback=lambda status, _details: self.on_status(owner, status),
            error_callback=lambda error: self.on_status(owner, 'connection_failed', error),
        )

    def on_status(self, owner, status, error=''):
        with self.lock:
            if owner != self.owner:
                return
            if status == 'connection_restored':
                self.generation += 1
                self.bid.connection_changed('SUBSCRIBED', self.generation)
            elif status == 'invalid_snap_quote_frame':
                self.bid.record_invalid_frame(self.generation)
                self.rejections[self.bid.reason] += 1
                self.overflow |= len(self.invalid_frames) == self.invalid_frames.maxlen
                self.invalid_frames.append((self.generation, self.clock()))
            elif status in ('connection_lost', 'reconnecting', 'connection_failed'):
                self.bid.connection_changed('DISCONNECTED', self.generation)
                self.last_receipt = None
                if status == 'connection_failed':
                    self.failure = ('STREAM_HTTP_429_CONNECTION_LIMIT' if 'HTTP 429' in error
                                    else 'STREAM_CONNECTION_FAILED')

    def on_tick(self, owner, raw):
        received_at = self.clock()
        with self.lock:
            if owner != self.owner or self.bid.generation is None:
                return
            tick = self.classifier.classify(raw | {'ingest_ts': received_at},
                                            connection_generation=self.generation)
            book = self.bid.observe(tick)
            if book is None:
                self.rejections[self.bid.reason] += 1
            if not tick.identity_valid or tick.exchange_ts is None:
                return
            if self.last_receipt is not None:
                gap_ms = (received_at - self.last_receipt).total_seconds() * 1000
                self.max_gap_ms = max(self.max_gap_ms, gap_ms)
            self.last_receipt = received_at
            self.overflow |= len(self.samples) == self.samples.maxlen
            self.age_ms.append((received_at - tick.exchange_ts).total_seconds() * 1000)
            self.samples.append(StreamBook(tick.exchange_ts, received_at, self.generation, book))
            if (self.reconnect is not None and not self.reconnect['received_fresh_bid_after']
                    and book is not None and book.bid is not None):
                self.reconnect['received_fresh_bid_after'] = True
                self.reconnect_fresh_bid_ms = round((self.monotonic() - self.reconnect_started) * 1000, 3)


def _quoted_levels(book):
    def level(value):
        return {'price': str(value[0]), 'quantity': value[1]} if value is not None else None
    return {'bid': level(book.bid), 'ask': level(book.ask)}


def _report(capture, full_samples, failure, attempts):
    samples = list(capture.samples)
    # LiveBid supplies a book here only after the live identity, freshness
    # and sequence checks. Compare the best level with the proposed exit size.
    fresh_bid_sizes = [row.book.bid[1] for row in samples if row.book is not None and row.book.bid is not None]
    contract = capture.bid.contract
    comparisons = []
    for full in full_samples:
        outcome, reason, evidence = compare_book(full, samples, capture.invalid_frames)
        comparisons.append({
            'outcome': outcome, 'reason': reason, 'full_exchange_at': full.exchange_at.isoformat(),
            'requested_at': full.requested_at.isoformat(), 'received_at': full.received_at.isoformat(),
            'round_trip_ms': full.round_trip_ms, **_quoted_levels(full.book),
            'stream_evidence': [{
                'exchange_at': row.exchange_at.isoformat(), 'received_at': row.received_at.isoformat(),
                'generation': row.generation,
                'levels': _quoted_levels(row.book) if row.book is not None else None,
            } for row in evidence],
        })
    totals = Counter(row['outcome'] for row in comparisons)
    ages = sorted(age for age in capture.age_ms if age >= 0)
    age_limit_ms = capture.bid.max_age_seconds * 1000
    reconnect_ok = capture.reconnect is not None and all(capture.reconnect.values())
    if failure:
        result = 'BLOCKED'
    elif totals['DISCREPANT']:
        result = 'DISCREPANT'
    elif totals['COMPARABLE'] >= MIN_STABLE_MATCHES and reconnect_ok and not capture.overflow:
        result = 'COMPARABLE'
    else:
        result = 'INCONCLUSIVE'
    return {
        'result': result, 'failure': failure,
        'contract': {'exchange': contract.exchange, 'token': contract.token, 'symbol': contract.symbol,
                     'lot_size': contract.lot_size, 'tick_size': str(contract.tick_size),
                     'expiry': str(contract.expiry)},
        'full_requests': attempts, 'counts': dict(totals),
        'comparisons': comparisons, 'controlled_reconnect': capture.reconnect,
        'reconnect_to_first_fresh_bid_ms': capture.reconnect_fresh_bid_ms,
        'stream': {
            'samples': len(samples), 'capture_overflow': capture.overflow, 'rejections': dict(capture.rejections),
            'fresh_bid_samples': len(fresh_bid_sizes), 'exit_quantity': capture.exit_quantity,
            'fresh_bid_covering_exit_samples': sum(size >= capture.exit_quantity for size in fresh_bid_sizes),
            'bid_age_limit_ms': age_limit_ms, 'future_timestamps': len(capture.age_ms) - len(ages),
            'older_than_limit': sum(age > age_limit_ms for age in ages),
            'median_ms': round(ages[ceil(len(ages) * 0.50) - 1], 3) if ages else None,
            'p95_ms': round(ages[ceil(len(ages) * 0.95) - 1], 3) if ages else None,
            'worst_ms': round(ages[-1], 3) if ages else None,
            'max_receipt_gap_ms': round(capture.max_gap_ms, 3),
        },
    }


def _stop_stream(stream):
    stream.stop_stream()
    if stream.thread is None:
        return True
    stream.thread.join(timeout=2)
    return not stream.thread.is_alive()


def run_probe(capture, stream_factory, get_full, *, monotonic=time.monotonic, sleep=time.sleep):
    stream = capture.new_stream(stream_factory)
    full_samples = []
    failure = None
    attempts = 0
    started = monotonic()
    deadline = started + WINDOW_SECONDS
    next_read = started + MIN_READ_SPACING
    try:
        stream.start_stream()
        while attempts < MAX_FULL_READS and next_read <= deadline - 5:
            sleep(max(0, next_read - monotonic()))
            if capture.failure or monotonic() > deadline - 5:
                break
            if capture.reconnect is None and monotonic() - started >= WINDOW_SECONDS / 2:
                old_stream = stream
                stream = capture.new_stream(stream_factory, reconnect=True)
                if not _stop_stream(old_stream):
                    raise ProbeError('STREAM_STOP_TIMEOUT')
                stream.start_stream()
            if monotonic() > deadline - 5:
                break
            attempts += 1
            full_samples.append(get_full())
            next_read = monotonic() + MIN_READ_SPACING
        if not capture.failure:
            sleep(max(0, deadline - monotonic()))
    except ProbeError as error:
        failure = str(error)
    finally:
        if not _stop_stream(stream) and not failure:
            failure = 'STREAM_STOP_TIMEOUT'
    with capture.lock:
        capture.owner += 1  # Ignore callbacks racing with final report generation.
        return _report(capture, full_samples, failure or capture.failure, attempts)


def _selected_contract(symbol, token, master_path):
    from myQuant.utils.cache_manager import build_contract_snapshot_from_cache
    from myQuant.utils.clock import configure_market_timezone
    from myQuant.utils.config_helper import RunProfile, create_config_from_defaults
    from myQuant.utils.contract_snapshot import assert_contract_snapshot_fresh, parse_contract_snapshot

    if not is_nifty_symbol(symbol) or not symbol.endswith(('CE', 'PE')) or not token.isascii() or not token.isdigit():
        raise ProbeError('SELECT_ONE_NFO_NIFTY_OPTION')
    config = create_config_from_defaults(RunProfile.STREAM_LIVE)
    configure_market_timezone(config['session']['timezone'])
    mapping = config['instrument_mappings']['NIFTY']
    snapshot = build_contract_snapshot_from_cache(
        symbol=symbol, token=token, exchange='NFO', instrument_type='OPTIDX',
        fallback_tick_size=mapping['tick_size'], master_path=str(master_path),
    )
    config['instrument'].update(symbol=symbol, token=token, exchange='NFO',
                                instrument_type='NIFTY', contract_snapshot=snapshot)
    mapping.update(lot_size=snapshot['lot_size'], tick_size=snapshot['tick_size'])
    now = utc_now()
    assert_contract_snapshot_fresh(config, reference_time=now)
    contract = parse_contract_snapshot(config)
    try:
        expiry = date.fromisoformat(contract.expiry or '')
    except ValueError:
        expiry = datetime.strptime(contract.expiry or '', '%d%b%Y').date()
    if contract.instrument_type != 'OPTIDX' or expiry < now.astimezone(IST).date():
        raise ProbeError('SELECT_AN_UNEXPIRED_NFO_NIFTY_OPTION')
    return config, contract


def _broker_headers(api_key, jwt, local_ip, public_ip, mac_address):
    try:
        local_ip = str(ip_address(local_ip))
        public_ip = str(ip_address(public_ip))
    except ValueError:
        raise ProbeError('INVALID_CLIENT_IP_HEADERS') from None
    normalized_mac = mac_address.replace('-', ':')
    if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', normalized_mac):
        raise ProbeError('INVALID_CLIENT_MAC_HEADER')
    return {'Authorization': 'Bearer ' + jwt, 'X-PrivateKey': api_key,
            'X-ClientLocalIP': local_ip, 'X-ClientPublicIP': public_ip, 'X-MACAddress': normalized_mac,
            'X-UserType': 'USER', 'X-SourceID': 'WEB', 'Accept': 'application/json',
            'Content-Type': 'application/json'}


def main(argv=None):
    from myQuant.utils.cache_manager import DEFAULT_MASTER_PATH

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture', action='store_true', required=True,
                        help='Run one bounded broker capture during an approved market-hours window')
    parser.add_argument('--symbol', required=True)
    parser.add_argument('--token', required=True)
    parser.add_argument('--master', type=Path, default=Path(DEFAULT_MASTER_PATH))
    parser.add_argument('--exit-quantity', type=int,
                        help='Quantity in units for the best-bid depth check (default: one contract lot)')
    parser.add_argument('--local-ip', required=True)
    parser.add_argument('--public-ip', required=True)
    parser.add_argument('--mac-address', required=True)
    args = parser.parse_args(argv)
    try:
        config, contract = _selected_contract(args.symbol, args.token, args.master)
        capture = QuoteCapture(config, contract, exit_quantity=args.exit_quantity)
        from myQuant.config.defaults import load_live_trading_credentials
        from myQuant.live.login import SmartAPISessionManager, _rest_access_token
        from myQuant.live.websocket_stream import WebSocketTickStreamer

        credentials = load_live_trading_credentials()
        api_key, client = credentials['api_key'], credentials['client_code']
        if not api_key or not client:
            raise ProbeError('SMARTAPI_IDENTITY_MISSING')
        session = SmartAPISessionManager(api_key, client, '', '').load_session_from_file()
        if not session or session.get('client_code') != client:
            raise ProbeError('MATCHING_CACHED_SMARTAPI_SESSION_REQUIRED')
        auth_token = _rest_access_token(session.get('jwt_token'))
        feed_token = session.get('feed_token')
        if not auth_token or not isinstance(feed_token, str) or not feed_token.strip():
            raise ProbeError('CACHED_SMARTAPI_TOKENS_MISSING')
        headers = _broker_headers(api_key, auth_token, args.local_ip, args.public_ip, args.mac_address)

        def stream_factory(**callbacks):
            return WebSocketTickStreamer(
                api_key=api_key, client_code=client, feed_token=feed_token, auth_token=auth_token,
                feed_type='SNAP_QUOTE', run_profile='STREAM_LIVE', **callbacks,
                symbol_tokens=[{'symbol': contract.symbol, 'token': contract.token, 'exchange': contract.exchange}],
            )

        with requests.Session() as http:
            report = run_probe(capture, stream_factory, lambda: read_full(http, headers, contract))
        report['contract']['master_as_of'] = contract.master_as_of.isoformat()
    except ProbeError as error:
        report = {'result': 'BLOCKED', 'failure': str(error)}
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        report = {'result': 'BLOCKED', 'failure': f'PROBE_SETUP_{type(error).__name__}'}
    print(json.dumps(report, indent=2))
    return 0 if report['result'] == 'COMPARABLE' else 1


if __name__ == '__main__':
    raise SystemExit(main())
