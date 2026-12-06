"""No broker connection: actual worker/callback/engine paths with controlled I/O."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import queue
import ssl
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager
from myQuant.live.broker_order_updates import BrokerOrderUpdates, BrokerUpdateEvent
from myQuant.live.execution_contract import (
    AccountObservation, FundsObservation, OrderObservation, OrderStatus, PositionObservation, Side,
)
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.profiles.broker_stream import BrokerStreamSource
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests import test_runtime_smoke as runtime_cases
from myQuant.tests.test_execution_contract import request
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import validate_and_freeze_config


class UpdateFixture:
    def setUp(self):
        self.at = datetime(2026, 11, 7, 5, tzinfo=timezone.utc)
        self.events = []
        self.rows = []
        self.read = Mock(side_effect=lambda at: {
            'account_id': 'CLIENT', 'as_of': at, 'positions': tuple(self.rows), 'orders': (), 'trades': ()})
        self.funds = Mock(side_effect=lambda at, **kw: CapitalObservation(Decimal('10000'), at))
        self.service = BrokerOrderUpdates(
            account_id='CLIENT', api_key='key',
            session_info={'jwt_token': 'Bearer Bearer token', 'feed_token': 'feed'},
            read_account=self.read, read_capital=self.funds,
            callback=self.events.append, clock=lambda: self.at)
        self.ws = Mock()
        self.service._socket = self.ws

    def message(self, status='AB00', **overrides):
        body = {'user-id': 'CLIENT', 'status-code': '200', 'order-status': status,
                'error-message': '', 'orderData': {} if status == 'AB00' else {
                    'orderid': '123', 'filledshares': '999999', 'status': 'complete'}}
        body.update(overrides)
        self.service._on_message(self.ws, json.dumps(body))

    def connect_and_read(self):
        self.message()
        self.service._read_once()
        return self.events[-1]


class BrokerOrderUpdateTests(UpdateFixture, unittest.TestCase):
    def test_connected_socket_alone_never_confirms_flat(self):
        self.message()
        self.assertIsNone(self.events[-1].account)
        self.assertFalse(self.read.called)
        self.service._read_once()
        self.assertEqual(self.events[-1].account.positions, ())

    def test_duplicate_and_out_of_order_updates_only_read_broker_quantity(self):
        self.rows[:] = [{'tradingsymbol': 'NIFTY10NOV2624000CE', 'symboltoken': '12345',
                        'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': '65'}]
        self.connect_and_read()
        for status in ('AB05', 'AB05', 'AB01', 'AB02'):
            self.message(status)
        self.service._read_once()
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.events[-1].account.positions[0].net_quantity, 65)
        self.assertEqual(self.events[-1].account.orders, ())
        self.assertEqual(self.events[-1].account.completion_blockers(), (
            'Broker reports open exposure', 'Broker trades and intraday positions need reconciliation',
        ))

    def test_invalid_auth_account_codes_and_messages_close_and_block(self):
        for changes in ({'user-id': 'OTHER'}, {'status-code': '401'},
                        {'order-status': 'AB99'}, {'orderData': None},
                        {'error-message': 'authentication failure'}):
            self.connect_and_read()
            revision = self.events[-1].revision
            self.message(**changes)
            self.assertFalse(self.service.is_current(revision))
            self.assertEqual(self.events[-1].reason, 'ORDER_UPDATE_INVALID')
            self.assertIsNone(self.events[-1].account)
        self.assertEqual(self.ws.close.call_count, 5)

    def test_malformed_json_and_update_before_auth_are_unknown(self):
        self.message('AB05')
        self.assertEqual(self.events[-1].reason, 'ORDER_UPDATE_INVALID')
        for text in ('[1,2]', 'not json', 'null'):
            self.service._on_message(self.ws, text)
            self.assertIsNone(self.events[-1].account)

    def test_missing_order_identity_cannot_be_a_valid_update(self):
        self.connect_and_read()
        self.message('AB05', orderData={})
        self.assertEqual(self.events[-1].reason, 'ORDER_UPDATE_INVALID')

    def test_late_callback_from_old_socket_does_not_invalidate_new_connection(self):
        event = self.connect_and_read()
        old = self.ws
        self.ws = Mock()
        self.service._socket = self.ws
        self.message()
        self.service._read_once()
        fresh = self.events[-1]
        count = len(self.events)
        self.service._on_close(old)
        self.service._on_error(old, RuntimeError('old error'))
        self.service._on_message(old, 'bad frame')
        self.assertEqual(len(self.events), count)
        self.assertTrue(self.service.is_current(fresh.revision))
        self.assertFalse(self.service.is_current(event.revision))

    def test_read_crossing_update_or_disconnect_is_discarded(self):
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect):
                self.message()
                self.events.clear()
                def crossing(at):
                    if disconnect:
                        self.service._on_close(self.ws)
                    else:
                        self.message('AB05')
                    return {'account_id': 'CLIENT', 'as_of': at, 'positions': (), 'orders': ()}
                self.read.side_effect = crossing
                self.service._read_once()
                self.assertTrue(self.events)
                self.assertTrue(all(e.account is None for e in self.events))

    def test_failed_read_or_wrong_account_is_never_empty_success(self):
        for value in (RuntimeError('failed'), {'account_id': 'OTHER', 'as_of': self.at,
                                             'positions': (), 'orders': ()}):
            self.message()
            if isinstance(value, Exception):
                self.read.side_effect = value
            else:
                self.read.side_effect = None
                self.read.return_value = value
            self.service._read_once()
            self.assertEqual(self.events[-1].reason, 'BROKER_ACCOUNT_READ_FAILED')
            self.assertIsNone(self.events[-1].account)

    def test_funds_failure_does_not_hide_broker_exposure(self):
        self.funds.side_effect = RuntimeError('funds failed')
        event = self.connect_and_read()
        self.assertIsNotNone(event.account)
        self.funds.assert_not_called()
        self.service._read_capital_once()
        funds_event = self.events[-1]
        self.assertEqual(funds_event.reason, 'BROKER_FUNDS_OBSERVED')
        self.assertTrue(funds_event.capital_error)
        self.assertIsNone(funds_event.capital)

    def test_account_publishes_while_rms_is_blocked(self):
        requested, release = threading.Event(), threading.Event()

        def slow_funds(at, **kwargs):
            requested.set()
            if not release.wait(3):
                raise TimeoutError('Test did not release the funds read')
            return CapitalObservation(Decimal('10000'), at)

        self.funds.side_effect = slow_funds
        self.message()
        worker = threading.Thread(target=self.service._read_capital_once)
        worker.start()
        try:
            self.assertTrue(requested.wait(1))
            self.service._read_once()
            self.assertEqual(self.events[-1].reason, 'BROKER_ACCOUNT_CONFIRMED')
            self.assertIsNotNone(self.events[-1].account)
            self.assertTrue(worker.is_alive())
            self.service._on_close(self.ws)
        finally:
            release.set()
            worker.join(3)
        self.assertEqual(self.events[-1].reason, 'ORDER_UPDATES_DISCONNECTED')

    def test_funds_event_stays_valid_across_order_notifications(self):
        self.message()
        self.service._read_capital_once()
        funds = self.events[-1]
        self.message('AB05')
        self.assertFalse(self.service.is_current(funds.revision))
        self.assertTrue(self.service.is_connection_current(funds.connection_epoch))

    def test_worker_blocks_in_io_while_engine_handoff_returns(self):
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        original = self.read.side_effect
        def blocked(at):
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test release missing')
            completed.set()
            return original(at)
        self.read.side_effect = blocked
        self.message()
        thread = threading.Thread(target=self.service._reader_loop)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.service.request_refresh()
            self.assertFalse(completed.is_set())
            self.assertEqual(self.read.call_count, 1)
        finally:
            release.set()
            self.service._stop.set()
            self.service._wake.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_coalesced_worker_reads_obey_minimum_gap(self):
        times = []
        done = threading.Event()
        def read(at):
            times.append(time.monotonic())
            if len(times) == 1:
                self.message('AB05')
                for _ in range(20):
                    self.message('AB05')
            else:
                done.set()
            return {'account_id': 'CLIENT', 'as_of': at, 'positions': (), 'orders': ()}
        self.read.side_effect = read
        self.message()
        thread = threading.Thread(target=self.service._reader_loop)
        thread.start()
        try:
            self.assertTrue(done.wait(4))
            self.assertGreaterEqual(times[1] - times[0], 1.04)
            self.assertEqual(len(times), 2)
        finally:
            self.service._stop.set()
            self.service._wake.set()
            thread.join(3)

    def test_verified_tls_ping_and_canonical_headers(self):
        options = {}
        def factory(url, **kw):
            options.update(url=url, **kw)
            ws = Mock()
            def run(**run_kw):
                options.update(run_kw)
                self.service._stop.set()
            ws.run_forever.side_effect = run
            return ws
        self.service._socket_factory = factory
        self.service._socket_loop()
        self.assertEqual(options['sslopt']['cert_reqs'], ssl.CERT_REQUIRED)
        self.assertTrue(options['sslopt']['check_hostname'])
        self.assertTrue(options['sslopt']['ca_certs'])
        self.assertEqual(options['header']['Authorization'], 'Bearer token')
        self.assertEqual(options['ping_interval'], 10)
        self.assertEqual(options['ping_timeout'], 5)

    def test_socket_loop_reconnects_and_requires_new_rest_confirmation(self):
        connections, accepted = [], []
        def factory(url, **callbacks):
            ws = Mock()
            connections.append(ws)
            def run(**kw):
                callbacks['on_open'](ws)
                self.assertFalse(self.service.is_current(self.service._revision))
                self.ws = ws
                self.message()
                self.assertIsNone(self.events[-1].account)
                self.service._read_once()
                accepted.append(self.events[-1])
                callbacks['on_close'](ws)
                self.assertFalse(self.service.is_current(accepted[-1].revision))
            ws.run_forever.side_effect = run
            return ws
        self.service._socket_factory = factory
        with patch.object(self.service._stop, 'wait', side_effect=[False, True]) as wait:
            self.service._socket_loop()
        self.assertEqual(len(connections), 2)
        self.assertEqual(len(accepted), 2)
        self.assertTrue(all(e.account is not None for e in accepted))
        self.assertGreater(accepted[1].revision, accepted[0].revision)
        self.assertEqual(wait.call_count, 2)

    def test_stop_invalidates_read_and_closes_owned_socket(self):
        event = self.connect_and_read()
        self.service.stop()
        self.assertFalse(self.service.is_current(event.revision))
        self.ws.close.assert_called_once()
        self.assertEqual(self.events[-1].reason, 'ORDER_UPDATES_STOPPED')

    def test_connection_opening_after_stop_closes_immediately(self):
        self.service.stop()
        self.ws.reset_mock()
        self.service._on_open(self.ws)
        self.ws.close.assert_called_once()
        self.read.assert_not_called()

    def test_auth_timeout_closes_unauthenticated_connection(self):
        self.service._opened_at = 0
        with patch('myQuant.live.broker_order_updates.time.monotonic', return_value=11):
            self.service._check_auth_timeout()
        self.ws.close.assert_called_once()
        self.assertEqual(self.events[-1].reason, 'ORDER_UPDATES_AUTH_TIMEOUT')

    def test_closed_socket_has_no_late_auth_timeout_or_duplicate_disconnect(self):
        self.service._on_open(self.ws)
        self.connect_and_read()
        self.service._on_close(self.ws)
        count = len(self.events)
        self.service._on_close(self.ws)
        with patch('myQuant.live.broker_order_updates.time.monotonic', return_value=1e20):
            self.service._check_auth_timeout()
        self.assertEqual(len(self.events), count)
        self.ws.close.assert_not_called()


class EngineUpdateFixture(UpdateFixture):
    def setUp(self):
        super().setUp()
        fixture = runtime_cases.BrokerAccountReadTests()
        fixture.setUp()
        self.trader = fixture.trader
        self.trader._engine_thread_id = threading.get_ident()
        self.trader._engine_events = queue.SimpleQueue()
        self.trader._flatten_reason = None
        self.trader._engine_tick_count = 0
        self.trader._last_runtime_now = self.at
        self.trader.source = SimpleNamespace(
            broker_updates_active=True,
            request_account_refresh=self.service.request_refresh,
            is_broker_account_current=self.service.is_current,
            is_broker_connection_current=self.service.is_connection_current)
        self.service._callback = self.trader._enqueue_broker_update

    def drain(self):
        with patch('myQuant.live.trader.runtime_now', return_value=self.at):
            while not self.trader._engine_events.empty():
                self.trader._process_engine_event(self.trader._engine_events.get_nowait())

class EngineBrokerUpdateTests(EngineUpdateFixture, unittest.TestCase):
    def test_queue_fresh_reconnect_and_completion(self):
        self.message()
        self.drain()
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.service._read_once()
        self.drain()
        self.assertEqual(self.trader._completion_blockers(self.at), ())
        self.service._on_close(self.ws)
        # A disconnect invalidates immediately, before its queue event runs.
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.drain()
        self.message()
        self.drain()
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.service._read_once()
        self.drain()
        self.assertEqual(self.trader._completion_blockers(self.at), ())

    def test_queued_old_read_cannot_clear_disconnect(self):
        self.message()
        self.service._read_once()
        self.service._on_close(self.ws)
        self.drain()
        self.assertEqual(self.trader._completion_blockers(self.at), ('Broker account state is unavailable',))
        self.assertFalse(self.trader.feed_health_monitor.get_snapshot().reconciliation_trusted)

    def test_clock_refresh_only_enqueues_no_engine_rest(self):
        self.trader.capital.refresh = Mock(side_effect=AssertionError('engine attempted REST'))
        self.trader._refresh_live_account_health(self.at, force_reconciliation=True)
        self.trader.capital.refresh.assert_not_called()
        self.read.assert_not_called()

    def test_stale_queued_view_cannot_clear_gate(self):
        self.message()
        self.service._read_once()
        self.at += timedelta(seconds=61)
        self.drain()
        self.assertIsNone(self.trader.broker_account_view(self.at))

    def test_paper_rejects_broker_event(self):
        self.trader.config['run_profile'] = 'STREAM_PAPER'
        with self.assertRaises(RuntimeError):
            self.trader._process_broker_update(BrokerUpdateEvent(1, self.at, 'TEST'), self.at)

    def test_flatten_only_progresses_after_fresh_confirmation(self):
        self.trader._flatten_reason = 'Stop'
        self.trader._progress_flatten = Mock()
        self.message()
        self.drain()
        self.trader._progress_flatten.assert_not_called()
        self.service._read_once()
        self.drain()
        self.trader._progress_flatten.assert_called_once_with(at=self.at)

    def test_pending_update_blocks_buy_at_actual_resolver_commit(self):
        self.message()
        self.service._read_once()
        self.drain()
        self.trader.strategy = Mock()
        self.trader.executor = Mock()
        self.trader._shutdown_requested = False
        self.message('AB05')
        # Deliberately do not drain: commit must observe transport invalidation.
        self.trader._execute_signal(
            SimpleNamespace(action='BUY', price=200, reason='Metric match'),
            SimpleNamespace(ingest_ts=self.at, exchange_ts=self.at), Mock())
        self.trader.strategy.cancel_pending_entry.assert_called_once_with('EXECUTION_NOT_SETTLED')
        self.trader.executor.submit.assert_not_called()

    def test_ticks_continue_while_account_worker_is_blocked(self):
        entered, release = threading.Event(), threading.Event()
        def blocked(at):
            entered.set()
            release.wait(3)
            return {'account_id': 'CLIENT', 'as_of': at, 'positions': (), 'orders': ()}
        self.read.side_effect = blocked
        self.message()
        worker = threading.Thread(target=self.service._reader_loop)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.trader._process_raw_tick = Mock()
            with patch('myQuant.live.trader.runtime_now', return_value=self.at):
                self.trader._process_engine_event(RawTickEngineEvent({}, 'NIFTY'))
            self.trader._process_raw_tick.assert_called_once()
            self.assertEqual(self.trader._engine_tick_count, 1)
            self.assertIsNone(self.trader.broker_account_view(self.at))
        finally:
            release.set()
            self.service._stop.set()
            self.service._wake.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())

    def test_completed_refresh_supersedes_old_view_before_queue_delivery(self):
        self.message()
        self.service._read_once()
        self.drain()
        self.assertIsNotNone(self.trader.broker_account_view(self.at))
        self.service.request_refresh(force=True)
        self.read.side_effect = RuntimeError('account read failed')
        self.service._read_once()
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.drain()
        self.assertFalse(self.trader.feed_health_monitor.get_snapshot().reconciliation_trusted)
        self.assertEqual(self.trader.broker_account_status(self.at).blocker, 'Broker account state is unavailable')
        self.assertFalse(self.service._pending)  # An idle account uses its normal cadence.


class LiveFillFollowupTests(EngineUpdateFixture, unittest.TestCase):
    def prepare_entry(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = IntentJournal(
            Path(directory.name), account_id='CLIENT', run_profile='STREAM_LIVE', authorization_id='test')
        self.addCleanup(self.journal.close)
        self.trader.intent_journal = self.journal
        configure_market_timezone('Asia/Kolkata')
        entry = request(account_id='CLIENT', created_at=self.at + timedelta(milliseconds=120))
        config = self.trader.config
        config['instrument']['symbol'] = entry.contract.symbol
        runtime_cases.add_contract_snapshot(config)
        config['instrument']['token'] = entry.contract.token
        config['instrument']['contract_snapshot']['token'] = entry.contract.token
        config['instrument']['contract_snapshot']['expiry'] = entry.contract.expiry.isoformat()
        frozen = validate_and_freeze_config(config)
        self.trader.position_manager = PositionManager(frozen, self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        gateway = Mock(spec=['orders', 'account', 'submit'])
        gateway.orders.return_value = ()
        gateway.account.return_value = AccountObservation(
            'CLIENT', entry.created_at, (), FundsObservation(Decimal('28000'), Decimal(0), Decimal(0)))
        gateway.submit.return_value = OrderObservation(
            'entry-order', entry, OrderStatus.OPEN, 0, 130, 0, None, entry.created_at)
        self.journal.submit(gateway, entry)
        self.entry_request = entry
        self.trade = {
            'orderid': 'entry-order', 'fillid': 'fill-1', 'tradingsymbol': entry.contract.symbol,
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'transactiontype': 'BUY',
            'fillsize': '65', 'fillprice': '199.95', 'filltime': '10:30:00',
        }
        self.order = {
            'orderid': 'entry-order', 'status': 'open', 'symboltoken': entry.contract.token,
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'filledshares': '65',
        }
        self.position = {
            'tradingsymbol': entry.contract.symbol, 'symboltoken': entry.contract.token,
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': '65',
        }
        self.at += timedelta(seconds=1)

    def snapshot(self, at, trades):
        return {'account_id': 'CLIENT', 'as_of': at, 'positions': (self.position,),
                'orders': (self.order,), 'trades': tuple(trades)}

    def test_lagged_fill_fast_refresh_posts_the_partial_while_working(self):
        self.prepare_entry()
        self.read.side_effect = lambda at: self.snapshot(at, ())
        self.message()
        self.message('AB05')
        self.service._read_once()
        self.drain()
        status = self.trader.broker_account_status(self.at)
        self.assertEqual(status.observation.positions[0].net_quantity, 65)
        self.assertIsNone(status.execution_view)
        self.assertFalse(self.trader.feed_health_monitor.get_snapshot().reconciliation_trusted)
        self.assertEqual(self.trader.position_manager.confirmed_executions, ())
        self.assertTrue(self.service._pending)
        first_finished = self.service._last_read
        published = threading.Event()
        next_started = []

        def next_snapshot(at):
            next_started.append(time.monotonic())
            return self.snapshot(at, (self.trade,))

        def publish(event):
            self.trader._enqueue_broker_update(event)
            published.set()

        self.read.side_effect = next_snapshot
        self.service._callback = publish
        # No second WebSocket event is needed for this follow-up.
        worker = threading.Thread(target=self.service._reader_loop)
        worker.start()
        try:
            self.assertTrue(published.wait(3))
            with self.assertLogs('myQuant.live.trader', level='INFO') as events:
                self.drain()
            self.assertRegex(' '.join(events.output),
                             r'notification_to_confirmation_ms=\d+\.\d+ .*confirmation_to_application_ms=\d+\.\d+')
            self.assertGreaterEqual(next_started[0] - first_finished, 1.04)
            self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)
            verified = self.trader.broker_account_status(self.at)
            self.assertIs(verified.execution_view, verified.last_verified)
            self.assertTrue(self.trader.feed_health_monitor.get_snapshot().reconciliation_trusted)
            self.assertEqual(self.journal.state['orders']['entry-1']['phase'], 'ACKNOWLEDGED')
            self.assertFalse(self.service._pending)
            self.assertEqual(self.read.call_count, 2)
        finally:
            self.service._stop.set()
            self.service._wake.set()
            worker.join(3)

    def test_failed_account_read_uses_one_paced_retry_until_a_view_verifies(self):
        self.prepare_entry()
        self.read.side_effect = TimeoutError('mock account read failed')
        self.message()
        self.service._read_once()
        self.drain()
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.assertEqual(self.trader.broker_account_status(self.at).blocker, 'Broker account state is unavailable')
        self.assertTrue(self.service._pending)

        published = threading.Event()
        failed_at = self.service._last_read
        retry_started = []

        def fail_again(at):
            retry_started.append(time.monotonic())
            raise TimeoutError('mock retry failed')

        def publish(event):
            self.trader._enqueue_broker_update(event)
            if event.reason in ('BROKER_ACCOUNT_READ_FAILED', 'BROKER_ACCOUNT_CONFIRMED'):
                published.set()

        self.read.side_effect = fail_again
        self.service._callback = publish
        worker = threading.Thread(target=self.service._reader_loop)
        worker.start()
        try:
            self.assertTrue(published.wait(4))
            self.drain()
            self.assertGreaterEqual(retry_started[0] - failed_at, 1.04)
            self.assertEqual(self.read.call_count, 2)
            self.assertFalse(self.service._pending)
            self.assertIsNone(self.trader.broker_account_view(self.at))
            self.assertIn('Journal order outcome unresolved: entry-1', self.trader._completion_blockers(self.at))

            published.clear()
            self.read.side_effect = lambda at: self.snapshot(at, (self.trade,))
            self.message('AB05')
            self.assertTrue(published.wait(4))
            self.drain()
            self.assertIsNotNone(self.trader.broker_account_view(self.at))
            self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)
            self.assertFalse(self.service._pending)

            published.clear()
            self.read.side_effect = TimeoutError('a new failure after recovery')
            self.message('AB05')
            self.assertTrue(published.wait(4))
            self.drain()
            self.assertTrue(self.service._pending)
            self.assertIsNone(self.trader.broker_account_view(self.at))
        finally:
            self.service._stop.set()
            self.service._wake.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())

    def test_terminal_order_stays_pending_until_its_fill_is_applied(self):
        self.prepare_entry()
        self.order['status'] = 'cancelled'
        self.read.side_effect = lambda at: self.snapshot(at, ())
        self.message()
        self.service._read_once()
        self.drain()
        self.assertTrue(self.trader.broker_account_status(self.at).observation.orders[0].terminal)
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.assertIn('Journal order outcome unresolved: entry-1', self.trader._completion_blockers(self.at))
        self.assertEqual(self.trader.position_manager.confirmed_executions, ())

        self.read.side_effect = lambda at: self.snapshot(at, (self.trade,))
        self.service._read_once()
        self.drain()
        self.assertEqual(self.journal.state['orders']['entry-1']['phase'], 'TERMINAL')
        self.assertEqual(self.trader.position_manager.confirmed_executions[0].price, Decimal('199.95'))

        self.service.request_refresh(force=True)
        self.service._read_once()
        self.drain()
        self.assertEqual(len(self.trader.position_manager.confirmed_executions), 1)
        self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)

    def test_confirmed_exit_updates_remaining_quantity_and_gross_pnl(self):
        self.prepare_entry()
        self.order['status'] = 'cancelled'
        self.read.side_effect = lambda at: self.snapshot(at, (self.trade,))
        self.message()
        self.service._read_once()
        self.drain()
        self.assertEqual(self.journal.state['orders']['entry-1']['phase'], 'TERMINAL')

        sell = request(intent_id='exit-1', account_id='CLIENT', created_at=self.at,
                       side=Side.SELL, quantity=65, limit_price=Decimal('204.05'), reason='Take Profit 1')
        gateway = Mock(spec=['orders', 'account', 'submit'])
        gateway.orders.return_value = ()
        gateway.account.return_value = AccountObservation(
            'CLIENT', self.at, (PositionObservation(self.entry_request.contract, 65, Decimal('199.95')),),
            FundsObservation(Decimal('28000'), Decimal(0), Decimal(0)))
        gateway.submit.return_value = OrderObservation(
            'exit-order', sell, OrderStatus.OPEN, 0, 65, 0, None, self.at)
        self.journal.submit(gateway, sell)

        self.at += timedelta(seconds=1)
        self.read.side_effect = lambda at: {
            'account_id': 'CLIENT', 'as_of': at, 'positions': (),
            'orders': (self.order, dict(self.order, orderid='exit-order', status='complete')),
            'trades': (self.trade, dict(self.trade, orderid='exit-order', fillid='fill-2',
                                       transactiontype='SELL', fillprice='204.05', filltime='10:30:02')),
        }
        self.message('AB05')
        self.service._read_once()
        self.drain()
        self.assertFalse(self.trader.position_manager.positions)
        self.assertEqual(self.trader.position_manager.confirmed_realized_gross_pnl, Decimal('266.50'))
        self.assertEqual(self.journal.state['orders']['exit-1']['phase'], 'TERMINAL')
        self.assertEqual(self.trader._completion_blockers(self.at), ())

    def test_broker_identity_mismatch_preserves_exposure_pending_review(self):
        self.prepare_entry()
        self.order['status'] = 'cancelled'
        self.trade['symboltoken'] = 'wrong-token'
        self.read.side_effect = lambda at: self.snapshot(at, (self.trade,))
        self.message()
        self.service._read_once()
        self.drain()
        self.assertEqual(self.trader.position_manager.confirmed_executions, ())
        self.assertEqual(self.trader.broker_account_status(self.at).observation.positions[0].net_quantity, 65)
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.assertIn('Broker executions need operator review', self.trader._completion_blockers(self.at))
        self.assertEqual(self.journal.state['orders']['entry-1']['phase'], 'ACKNOWLEDGED')


class ProfileIsolationTests(unittest.TestCase):
    def test_live_source_binds_existing_session_and_readers(self):
        source = BrokerStreamSource.__new__(BrokerStreamSource)
        source._config = {'run_profile': 'STREAM_LIVE', 'feed_health': {
            'reconciliation_interval_sec': 30, 'margin_refresh_interval_sec': 10}}
        source._broker_updates = None
        source._adapter = Mock()
        source._adapter.credentials = {'client_code': 'CLIENT', 'api_key': 'key'}
        source._adapter.session_info = {'jwt_token': 'token', 'feed_token': 'feed'}
        capital, callback = Mock(), Mock()
        with patch('myQuant.live.broker_order_updates.BrokerOrderUpdates') as factory:
            source.start_broker_updates(callback, capital)
            options = factory.call_args.kwargs
            self.assertIs(options['read_account'], source._adapter.fetch_account_state)
            self.assertIs(options['read_capital'], capital.refresh)
            self.assertIs(options['callback'], callback)
            self.assertEqual(options['refresh_interval'], 30)
            self.assertEqual(options['capital_refresh_interval'], 10)
            factory.return_value.start.assert_called_once()

    def test_source_stops_account_worker_before_session_cleanup(self):
        source = BrokerStreamSource.__new__(BrokerStreamSource)
        trace = []
        source._broker_updates = Mock()
        source._adapter = Mock()
        source._broker_updates.stop.side_effect = lambda: trace.append('worker stopped')
        source._adapter.disconnect.side_effect = lambda: trace.append('session cleanup')
        source.disconnect()
        self.assertEqual(trace, ['worker stopped', 'session cleanup'])
        source._adapter.reset_mock()
        source._broker_updates.stop.side_effect = RuntimeError('reader still alive')
        with self.assertRaises(RuntimeError):
            source.disconnect()
        source._adapter.disconnect.assert_not_called()

    def test_paper_cannot_start_account_update_transport(self):
        source = BrokerStreamSource.__new__(BrokerStreamSource)
        source._config = {'run_profile': 'STREAM_PAPER'}
        with patch('myQuant.live.broker_order_updates.BrokerOrderUpdates') as factory:
            with self.assertRaises(RuntimeError):
                source.start_broker_updates(Mock(), Mock())
            factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
