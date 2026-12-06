"""Offline reduce-only SELL lifecycle using accepted broker snapshots."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager
from myQuant.live.angel_limit_placement import AngelLimitPlacement, PlacementOutcome
from myQuant.live.angel_policy import IST
from myQuant.live.execution_contract import Side
from myQuant.live.execution_journal import IntentJournal, JournalError
from myQuant.tests import test_runtime_smoke as runtime_cases
from myQuant.tests.test_broker_order_updates import EngineUpdateFixture
from myQuant.tests.test_execution_contract import AT, request
from myQuant.tests.test_live_placement_journal import recovery_row
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import validate_and_freeze_config


class LiveSellFixture(EngineUpdateFixture):
    def setUp(self):
        super().setUp()
        self.at = AT
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.trader.strategy = Mock()
        self.trader.executor = SimpleNamespace()
        self.trader._flatten_cancel_attempted = set()
        self.trader._stop_after_flatten = True
        self.trader.is_running = True
        self.trader.completion_blockers = ()
        self.trader.close_position = Mock()
        self.journal = self.open_journal()
        self.sdk = Mock()
        self.adapter = AngelLimitPlacement(
            SimpleNamespace(placeOrderFullResponse=self.sdk), account_id='CLIENT', contract=request().contract)
        self.contract = request().contract
        config = self.trader.config
        config['instrument']['symbol'] = self.contract.symbol
        runtime_cases.add_contract_snapshot(config)
        config['instrument']['token'] = self.contract.token
        config['instrument']['contract_snapshot'].update(
            token=self.contract.token, expiry=self.contract.expiry.isoformat())
        configure_market_timezone('Asia/Kolkata')
        self.trader.position_manager = PositionManager(
            validate_and_freeze_config(config), self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        guard = patch('socket.socket.connect', side_effect=AssertionError('SELL test must stay offline'))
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

    def queue_refresh(self):
        self.service.request_refresh(force=True)

    def place_entry(self, filled=130, status='complete', quantity=130):
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-order'}}
        result = self.journal.submit_live_entry(
            self.adapter, request(account_id='CLIENT', quantity=quantity), at=self.at,
            account_view=self.trader.broker_account_view, request_refresh=self.queue_refresh)
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.sdk.reset_mock()
        self.entry_order = recovery_row('entry', status=status, filledshares=str(filled), quantity=str(quantity))
        self.entry_trades = (self.fill('entry-order', 'buy-fill', 'BUY', filled, self.at),) if filled else ()
        self.publish(net=filled, orders=(self.entry_order,), trades=self.entry_trades)

    def publish(self, *, net, orders, trades):
        positions = () if not net else ({
            'tradingsymbol': self.contract.symbol, 'symboltoken': self.contract.token,
            'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': str(net),
        },)
        self.at += timedelta(seconds=1)
        self.read.side_effect = lambda at: dict(
            account_id='CLIENT', as_of=at, orders=orders, positions=positions, trades=trades)
        self.queue_refresh()
        self.service._read_once()
        self.drain()

    def sell(self, quantity, intent_id='exit-1'):
        return self.journal.submit_live_exit(
            self.adapter, request(account_id='CLIENT', side=Side.SELL, quantity=quantity,
                                  intent_id=intent_id, created_at=self.at),
            at=self.at, account_view=self.trader.broker_account_view, request_refresh=self.queue_refresh)

    def fill(self, order_id, fill_id, side, quantity, at):
        return dict(orderid=order_id, fillid=fill_id, transactiontype=side,
                    tradingsymbol=self.contract.symbol, symboltoken=self.contract.token,
                    exchange='NFO', producttype='INTRADAY', fillsize=str(quantity), fillprice='200.00',
                    filltime=at.astimezone(IST).strftime('%H:%M:%S'))

    def sell_row(self, tag, order_id, submitted_at, *, status='open', quantity=130, filled=0):
        return recovery_row(tag, orderid=order_id, uniqueorderid=f'{order_id}-unique',
                            transactiontype='SELL', status=status, quantity=str(quantity),
                            filledshares=str(filled),
                            updatetime=submitted_at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'))


class LiveReduceOnlySellTests(LiveSellFixture, unittest.TestCase):
    def test_timeout_partial_fill_and_fresh_exit_for_only_the_remaining_exposure(self):
        self.place_entry()
        self.trader._begin_flatten('Operator Stop')
        on_disk_during_send = []

        def timeout(payload):
            on_disk_during_send.append(json.loads(self.journal.path.read_text())['orders']['exit-1'])
            raise TimeoutError

        self.sdk.side_effect = timeout
        dispatched_at = self.at
        reads = self.read.call_count
        result = self.sell(130)
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.assertEqual(self.read.call_count, reads)
        self.assertTrue(self.service._pending)
        self.assertEqual(len(on_disk_during_send), 1)
        action = on_disk_during_send[0]
        self.assertEqual(action['phase'], 'UNKNOWN')
        self.assertEqual(action['request']['quantity'], 130)
        tag = action['request']['tag']
        self.assertEqual(self.sdk.call_args.args[0]['ordertag'], tag)
        self.assertEqual(self.sdk.call_args.args[0]['transactiontype'], 'SELL')
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        with self.assertRaisesRegex(JournalError, 'automatic resend is forbidden'):
            self.sell(130)
        with self.assertRaisesRegex(JournalError, 'Journal order outcome unresolved: exit-1'):
            self.sell(65, 'exit-2')

        row = self.sell_row(tag, 'sell-1', dispatched_at, filled=65)
        other = self.sell_row('manual', 'manual-order', dispatched_at)
        self.publish(net=130, orders=(self.entry_order, other), trades=self.entry_trades)
        self.assertIsNone(self.journal.state['orders']['exit-1']['order_id'])
        self.assertIn('SELL submission unresolved: awaiting the broker order tag', self.trader.completion_blockers)
        wrong_side = dict(row, transactiontype='BUY', filledshares='0')
        self.publish(net=130, orders=(self.entry_order, wrong_side), trades=self.entry_trades)
        self.assertIsNone(self.journal.state['orders']['exit-1']['order_id'])

        fills = (*self.entry_trades, self.fill('sell-1', 'sell-fill-1', 'SELL', 65, dispatched_at))
        for _ in range(2):
            self.publish(net=65, orders=(self.entry_order, row), trades=fills)
            saved = self.journal.state['orders']['exit-1']
            self.assertEqual((saved['order_id'], saved['phase']), ('sell-1', 'ACKNOWLEDGED'))
            current = self.trader.position_manager.positions['entry-order']
            self.assertEqual(current.current_quantity, 65)
            self.assertEqual(len(current.exit_transactions), 1)
            self.assertIn('Broker reports open exposure', self.trader.completion_blockers)
        with self.assertRaisesRegex(JournalError, 'Journal order outcome unresolved'):
            self.sell(65, 'exit-2')
        self.sdk.assert_called_once()

        cancelled = dict(row, status='cancelled')
        self.publish(net=65, orders=(self.entry_order, cancelled), trades=self.entry_trades)
        self.assertEqual(self.journal.state['orders']['exit-1']['phase'], 'ACKNOWLEDGED')
        self.publish(net=65, orders=(self.entry_order, cancelled), trades=fills)
        self.assertEqual(self.journal.state['orders']['exit-1']['phase'], 'TERMINAL')
        with self.assertRaisesRegex(JournalError, 'exceeds the broker-confirmed long'):
            self.sell(130, 'oversized-exit')
        self.assertTrue(self.trader.is_running)

        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'sell-2'}}
        final_sent = self.at
        result = self.sell(65, 'exit-2')
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        final = self.sell_row(self.sdk.call_args.args[0]['ordertag'], 'sell-2', final_sent,
                              status='complete', quantity=65, filled=65)
        final_fills = (*fills, self.fill('sell-2', 'sell-fill-2', 'SELL', 65, final_sent))
        self.publish(net=0, orders=(self.entry_order, cancelled, final), trades=final_fills)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.trader.completion_blockers, ())
        self.assertEqual(self.trader.position_manager.positions, {})
        self.assertEqual(self.sdk.call_count, 2)
        self.trader.close_position.assert_not_called()

    def test_stale_inconsistent_and_conflicting_broker_views_prevent_dispatch(self):
        self.place_entry()
        self.at += timedelta(seconds=61)
        with self.assertRaisesRegex(JournalError, 'current broker account'):
            self.sell(65)
        for net, trades in ((65, self.entry_trades), (130, None)):
            with self.subTest(net=net, trades=trades):
                self.publish(net=net, orders=(self.entry_order,), trades=trades)
                self.assertRegex(self.trader.broker_account_status(self.at).blocker, 'Broker trade[s ]')
                with self.assertRaisesRegex(JournalError, 'current broker account'):
                    self.sell(65)
        manual = self.sell_row('manual', 'manual-order', self.at)
        self.publish(net=130, orders=(self.entry_order, manual), trades=self.entry_trades)
        self.assertEqual(self.trader.broker_account_status(self.at).blocker, 'Broker reports an untracked working order')
        with self.assertRaisesRegex(JournalError, 'current broker account'):
            self.sell(65)
        fills = (*self.entry_trades, self.fill('manual-order', 'manual-fill', 'SELL', 65, self.at))
        self.publish(net=65, orders=(self.entry_order, dict(manual, status='cancelled', filledshares='65')),
                     trades=fills)
        status = self.trader.broker_account_status(self.at)
        self.assertEqual(status.blocker, 'Broker reports an untracked intraday execution')
        self.assertEqual(status.summary()['positions'][0]['net_quantity'], 65)
        with self.assertRaisesRegex(JournalError, 'current broker account'):
            self.sell(65)
        self.sdk.assert_not_called()

    def test_terminal_buy_without_a_fill_cannot_be_sold(self):
        self.place_entry(filled=0, status='cancelled')
        with self.assertRaisesRegex(JournalError, 'exceeds the broker-confirmed long'):
            self.sell(65)
        self.sdk.assert_not_called()

    def test_partial_buy_can_only_be_reduced_after_its_cancellation_settles(self):
        self.place_entry(filled=65, status='open')
        with self.assertRaisesRegex(JournalError, 'Journal order outcome unresolved'):
            self.sell(65)
        self.sdk.assert_not_called()
        self.publish(net=65, orders=(dict(self.entry_order, status='cancelled'),), trades=self.entry_trades)
        with self.assertRaisesRegex(JournalError, 'exceeds the broker-confirmed long'):
            self.sell(130)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'sell-1'}}
        self.assertIs(self.sell(65).outcome, PlacementOutcome.ACKNOWLEDGED)
        self.sdk.assert_called_once()

    def test_sell_requires_durable_write_before_dispatch(self):
        self.place_entry()
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')), \
             self.assertRaisesRegex(JournalError, 'Journal write failed'):
            self.sell(65)
        self.sdk.assert_not_called()
        self.journal.close()
        self.journal = self.open_journal()
        self.assertNotIn('exit-1', self.journal.state['orders'])

    def test_explicit_sell_rejection_settles_only_the_original_intent(self):
        self.place_entry()
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1006', 'data': None}
        self.assertIs(self.sell(65).outcome, PlacementOutcome.REJECTED)
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertEqual(self.journal.state['orders']['exit-1']['phase'], 'TERMINAL')
        self.assertEqual(self.journal.state['orders']['exit-1']['placement_rejection']['error_code'], 'AB1006')
        self.assertEqual(self.trader.broker_account_view(self.at).positions[0].net_quantity, 130)
        with self.assertRaisesRegex(JournalError, 'automatic resend is forbidden'):
            self.sell(65)
        self.sdk.assert_called_once()
