"""Working BUY cancellation through the real journal and broker fill resolver."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager
from myQuant.live.angel_buy_cancellation import AngelBuyCancellation, CancellationOutcome
from myQuant.live.angel_limit_placement import AngelLimitPlacement
from myQuant.live.execution_journal import IntentJournal, JournalError
from myQuant.tests import test_runtime_smoke as runtime_cases
from myQuant.tests.test_broker_order_updates import EngineUpdateFixture
from myQuant.tests.test_execution_contract import AT, request
from myQuant.tests.test_live_placement_journal import recovery_row
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import validate_and_freeze_config


class LiveBuyCancellationTests(EngineUpdateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.at = AT
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.trader.strategy = Mock()
        self.trader._flatten_cancel_attempted = set()
        self.trader._stop_after_flatten = True
        self.trader.is_running = True
        self.trader.completion_blockers = ()
        self.trader.close_position = Mock()
        self.trader.active_position_id = None
        self.journal = self.open_journal()
        self.sdk = Mock(return_value={'status': True, 'data': {
            'orderid': 'entry-order', 'uniqueorderid': 'entry-unique',
        }})
        self.adapter = AngelBuyCancellation(SimpleNamespace(cancelOrder=self.sdk), account_id='CLIENT')
        self.trader.executor = SimpleNamespace(buy_cancellation=self.adapter)
        self.entry = request(account_id='CLIENT')
        config = self.trader.config
        config['instrument']['symbol'] = self.entry.contract.symbol
        runtime_cases.add_contract_snapshot(config)
        config['instrument']['token'] = self.entry.contract.token
        config['instrument']['contract_snapshot'].update(
            token=self.entry.contract.token, expiry=self.entry.contract.expiry.isoformat())
        configure_market_timezone('Asia/Kolkata')
        self.trader.position_manager = PositionManager(
            validate_and_freeze_config(config), self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        guard = patch('socket.socket.connect', side_effect=AssertionError('Cancellation test must stay offline'))
        guard.start()
        self.addCleanup(guard.stop)
        self.message()
        self.service._read_once()
        self.drain()

    def open_journal(self):
        journal = IntentJournal(self.path, account_id='CLIENT', run_profile='STREAM_LIVE', authorization_id='test')
        self.addCleanup(journal.close)
        self.trader.intent_journal = journal
        return journal

    def place(self, *, timeout=False):
        sdk = Mock(return_value=self.sdk.return_value, side_effect=TimeoutError if timeout else None)
        placement = AngelLimitPlacement(
            SimpleNamespace(placeOrderFullResponse=sdk), account_id='CLIENT', contract=self.entry.contract,
        )
        self.journal.submit_live_entry(
            placement, self.entry, at=self.at, account_view=self.trader.broker_account_view,
            request_refresh=lambda: self.service.request_refresh(force=True),
        )
        return self.journal.state['orders'][self.entry.intent_id]['request']['tag']

    def publish(self, *, orders=(), positions=(), trades=()):
        self.at += timedelta(seconds=1)
        self.read.side_effect = lambda at: dict(
            account_id='CLIENT', as_of=at, orders=orders, positions=positions, trades=trades)
        self.service.request_refresh(force=True)
        self.service._read_once()
        self.drain()

    def broker_fill(self, quantity):
        contract = self.entry.contract
        position = {'tradingsymbol': contract.symbol, 'symboltoken': contract.token,
                    'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': str(quantity)}
        trade = {'orderid': 'entry-order', 'fillid': 'fill-1', 'tradingsymbol': contract.symbol,
                 'symboltoken': contract.token, 'exchange': 'NFO', 'producttype': 'INTRADAY',
                 'transactiontype': 'BUY', 'fillsize': str(quantity), 'fillprice': '199.95',
                 'filltime': '10:30:00'}
        return (position,), (trade,)

    def cancel(self):
        return self.journal.cancel_live_entry(
            self.adapter, at=self.at, account_view=self.trader.broker_account_view,
            request_refresh=lambda: self.service.request_refresh(force=True),
        )

    def saved_cancel(self):
        return self.journal.state['cancellations']['entry-order']

    def test_stop_waits_for_trade_book_and_preserves_the_racing_partial_fill(self):
        tag = self.place()
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        durable_during_send = []
        response = self.sdk.return_value

        def cancel(order_id, variety):
            durable_during_send.append(json.loads(self.journal.path.read_text())['cancellations'][order_id])
            return response

        self.sdk.side_effect = cancel
        previous_reads = self.read.call_count
        self.trader._begin_flatten('Operator Stop')
        self.assertEqual(self.read.call_count, previous_reads)
        self.assertTrue(self.service._pending)
        self.assertEqual(len(durable_during_send), 1)
        self.assertEqual(durable_during_send[0]['outcome'], 'UNKNOWN')
        self.assertFalse(durable_during_send[0]['resolved'])
        self.assertEqual(self.saved_cancel()['outcome'], 'ACKNOWLEDGED')
        self.assertFalse(self.saved_cancel()['resolved'])
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.saved_cancel()['outcome'], 'ACKNOWLEDGED')
        self.trader._begin_flatten('Operator Stop')
        self.sdk.assert_called_once_with('entry-order', 'NORMAL')

        order = recovery_row(tag, status='cancelled')
        positions, trades = self.broker_fill(65)
        self.publish(orders=(order,), positions=positions)
        self.assertFalse(self.saved_cancel()['resolved'])
        self.assertTrue(self.service._pending)
        self.assertEqual(self.trader.position_manager.confirmed_executions, ())
        self.assertIn('Journal cancellation outcome unresolved: entry-order', self.trader.completion_blockers)
        for _ in range(2):
            self.publish(orders=(order,), positions=positions, trades=trades)
            self.assertTrue(self.saved_cancel()['resolved'])
            self.assertEqual([fill.quantity for fill in self.trader.position_manager.confirmed_executions], [65])
            self.assertIn('Broker reports open exposure', self.trader.completion_blockers)
        self.assertTrue(self.trader.is_running)
        self.trader.close_position.assert_not_called()
        self.sdk.assert_called_once()

    def test_timeout_survives_restart_and_zero_fill_settlement_can_finish_stop(self):
        tag = self.place()
        order = recovery_row(tag, filledshares='0')
        self.publish(orders=(order,))
        self.sdk.side_effect = TimeoutError
        self.trader._begin_flatten('Operator Stop')
        self.journal.close()
        self.journal = self.open_journal()
        self.publish()
        self.assertEqual(self.saved_cancel()['outcome'], 'UNKNOWN')
        self.assertFalse(self.saved_cancel()['resolved'])
        self.assertTrue(self.trader.is_running)
        self.publish(orders=(order,))
        self.sdk.assert_called_once()
        self.publish(orders=(dict(order, status='cancelled'),))
        self.assertTrue(self.saved_cancel()['resolved'])
        self.assertFalse(self.trader.is_running)
        self.assertIsNotNone(self.journal.entry_block_reason())

    def test_full_fill_after_cancel_rejection_remains_long(self):
        tag = self.place()
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1013', 'data': None}
        self.trader._begin_flatten('Operator Stop')
        self.assertEqual(self.saved_cancel()['error_code'], 'AB1013')
        self.assertEqual(self.saved_cancel()['outcome'], 'REJECTED')
        self.assertFalse(self.saved_cancel()['resolved'])
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        positions, trades = self.broker_fill(130)
        self.publish(orders=(recovery_row(tag, status='complete', filledshares='130'),),
                     positions=positions, trades=trades)
        self.assertTrue(self.saved_cancel()['resolved'])
        self.assertEqual([fill.quantity for fill in self.trader.position_manager.confirmed_executions], [130])
        self.assertIn('Broker reports open exposure', self.trader.completion_blockers)
        self.sdk.assert_called_once()

    def test_flatten_waits_for_exact_recovered_id(self):
        tag = self.place(timeout=True)
        self.publish(orders=(recovery_row('manual', filledshares='0'),))
        self.trader._begin_flatten('Operator Stop')
        self.sdk.assert_not_called()
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        self.sdk.assert_called_once_with('entry-order', 'NORMAL')

    def test_wrong_order_or_journal_write_failure_blocks_dispatch(self):
        tag = self.place()
        for changes in ({'orderid': 'other'}, {'transactiontype': 'SELL'}, {'variety': 'STOPLOSS'},
                        {'status': 'cancel pending'}, {'status': 'complete', 'filledshares': '130'}):
            with self.subTest(changes=changes):
                self.publish(orders=(recovery_row(tag) | changes,))
                self.assertIsNone(self.cancel())
        self.sdk.assert_not_called()
        self.assertEqual(self.journal.state['cancellations'], {})
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        self.at += timedelta(seconds=61)
        self.assertIsNone(self.cancel())
        self.publish(orders=(recovery_row(tag, filledshares='0'),))
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')), \
             self.assertRaisesRegex(JournalError, 'Journal write failed'):
            self.cancel()
        self.sdk.assert_not_called()
        self.assertIn('Journal write failed', self.journal.entry_block_reason())
        self.journal.close()
        self.journal = self.open_journal()
        self.assertEqual(self.journal.state['cancellations'], {})

    def test_malformed_or_conflicting_responses_are_uncertain(self):
        for response in (None, {'status': True, 'data': {}},
                         {'status': True, 'data': {'orderid': 'other'}},
                         {'status': True, 'data': {'orderid': 'entry-order', 'uniqueorderid': 'other'}},
                         {'status': False, 'errorcode': 'AB2001', 'data': None}):
            with self.subTest(response=response):
                self.sdk.return_value = response
                result = self.adapter.cancel('entry-order', unique_order_id='entry-unique')
                self.assertIs(result.outcome, CancellationOutcome.UNKNOWN)
