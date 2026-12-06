"""Exercise live BUY placement through the durable journal without a broker connection."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager
from myQuant.live.angel_limit_placement import AngelLimitPlacement, PlacementOutcome
from myQuant.live.angel_policy import IST
from myQuant.live.broker_execution_reconciliation import apply_broker_executions
from myQuant.live.execution_contract import AccountObservation, FundsObservation
from myQuant.live.execution_journal import IntentJournal, JournalError
from myQuant.live.profiles.stream_live import BrokerAccountView
from myQuant.live.trader import LiveTrader
from myQuant.tests import test_runtime_smoke as runtime_cases
from myQuant.tests.test_broker_order_updates import EngineUpdateFixture
from myQuant.tests.test_execution_contract import AT, contract, request
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import validate_and_freeze_config


def recovery_row(tag, **changes):
    return {
        'orderid': 'entry-order', 'uniqueorderid': 'entry-unique',
        'tradingsymbol': contract().symbol, 'symboltoken': contract().token,
        'status': 'open', 'filledshares': '65', 'quantity': '130', 'transactiontype': 'BUY',
        'variety': 'NORMAL', 'ordertype': 'LIMIT', 'exchange': 'NFO',
        'producttype': 'INTRADAY', 'duration': 'DAY', 'ordertag': tag,
        'updatetime': AT.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'),
    } | changes


class LivePlacementJournalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.client = Mock(spec=['placeOrderFullResponse'])
        self.client.placeOrderFullResponse.return_value = {
            'status': True, 'data': {'orderid': 'entry-order', 'uniqueorderid': 'entry-unique'},
        }
        self.adapter = AngelLimitPlacement(self.client, account_id='PAPER', contract=contract())
        self.refresh = Mock()
        self.view = BrokerAccountView.from_response({
            'account_id': 'PAPER', 'as_of': AT, 'orders': (), 'positions': (), 'trades': (),
        })
        guard = patch('socket.socket.connect', side_effect=AssertionError('Placement test must stay offline'))
        guard.start()
        self.addCleanup(guard.stop)

    def journal(self, directory=None):
        journal = IntentJournal(directory or self.directory, account_id='PAPER',
                                run_profile='STREAM_LIVE', authorization_id='pilot-1')
        self.addCleanup(journal.close)
        return journal

    def place(self, journal, order=None, *, account_view=None):
        return journal.submit_live_entry(
            self.adapter, order or request(), at=AT, account_view=account_view or (lambda at: self.view),
            request_refresh=self.refresh,
        )

    def test_timeout_and_missing_ack_block_buy_until_reconciled_even_after_restart(self):
        for case in ('timeout', 'missing-ack'):
            with self.subTest(case=case):
                directory = self.directory / case
                self.client.placeOrderFullResponse.reset_mock()
                self.refresh.reset_mock()
                journal = self.journal(directory)
                on_disk_during_send = []
                competing_buy_errors = []
                recovery_during_send = []
                competing_sdk = Mock()
                competing_adapter = AngelLimitPlacement(
                    SimpleNamespace(placeOrderFullResponse=competing_sdk), account_id='PAPER', contract=contract(),
                )

                def transmit(payload):
                    on_disk_during_send.append(json.loads(journal.path.read_text(encoding='utf-8')))
                    recovery_during_send.append(journal.recover_live_entry(
                        self.snapshot(recovery_row(payload['ordertag']))))
                    try:
                        journal.submit_live_entry(
                            competing_adapter, request(intent_id='second'), at=AT, account_view=lambda at: self.view,
                            request_refresh=self.refresh,
                        )
                    except JournalError as exc:
                        competing_buy_errors.append(str(exc))
                    if case == 'timeout':
                        raise TimeoutError('No acknowledgement')
                    return {'status': True, 'data': {'uniqueorderid': 'entry-unique'}}

                self.client.placeOrderFullResponse.side_effect = transmit
                self.assertIs(self.place(journal).outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
                self.assertEqual(len(on_disk_during_send), 1)
                self.assertEqual(on_disk_during_send[0]['entry_claim'], 'entry-1')
                self.assertEqual(on_disk_during_send[0]['orders']['entry-1']['phase'], 'UNKNOWN')
                saved_tag = on_disk_during_send[0]['orders']['entry-1']['request']['tag']
                self.assertRegex(saved_tag, r'^Q[0-9a-f]{18}$')
                self.assertEqual(self.client.placeOrderFullResponse.call_args.args[0]['ordertag'], saved_tag)
                self.assertEqual(recovery_during_send, ['BUY submission unresolved: placement response pending'])
                self.assertEqual(len(competing_buy_errors), 1)
                self.assertIn('already claimed', competing_buy_errors[0])
                competing_sdk.assert_not_called()
                journal.close()
                recovered = self.journal(directory)
                recovered.observe_broker_view(self.view)
                self.assertIsNone(recovered.fault)
                self.assertEqual(recovered.blockers(), ('Journal order outcome unresolved: entry-1',))
                self.assertIsNone(recovered.state['orders']['entry-1']['order_id'])
                with self.assertRaisesRegex(JournalError, 'automatic resend is forbidden'):
                    self.place(recovered)
                with self.assertRaisesRegex(JournalError, 'already claimed'):
                    self.place(recovered, request(intent_id='different-buy'))

                trader = LiveTrader.__new__(LiveTrader)
                trader.intent_journal = recovered
                trader.strategy = Mock()
                with self.assertLogs('myQuant.live.trader', level='WARNING'):
                    trader._execute_signal(SimpleNamespace(action='BUY'),
                                           SimpleNamespace(exchange_ts=AT, ingest_ts=AT), None)
                trader.strategy.cancel_pending_entry.assert_called_once_with('PILOT_ENTRY_BLOCKED')
                self.client.placeOrderFullResponse.assert_called_once()
                self.refresh.assert_called_once_with()

    def test_process_exit_during_sdk_call_leaves_a_locked_slot(self):
        program = '''
import os, sys
from pathlib import Path
from types import SimpleNamespace
from myQuant.live.angel_limit_placement import AngelLimitPlacement
from myQuant.live.execution_journal import IntentJournal
from myQuant.live.profiles.stream_live import BrokerAccountView
from myQuant.tests.test_execution_contract import AT, contract, request

journal = IntentJournal(Path(sys.argv[1]), account_id='PAPER',
                        run_profile='STREAM_LIVE', authorization_id='pilot-1')
client = SimpleNamespace(placeOrderFullResponse=lambda payload: os._exit(17))
adapter = AngelLimitPlacement(client, account_id='PAPER', contract=contract())
view = BrokerAccountView('PAPER', AT, (), (), ())
journal.submit_live_entry(adapter, request(), at=AT, account_view=lambda at: view, request_refresh=lambda: None)
'''
        child = subprocess.run([sys.executable, '-B', '-c', program, str(self.directory)],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 17, child.stderr)
        recovered = self.journal()
        self.assertIsNone(recovered.fault)
        self.assertEqual(recovered.blockers(), ('Journal order outcome unresolved: entry-1',))
        with self.assertRaisesRegex(JournalError, 'already claimed'):
            self.place(recovered, request(intent_id='after-restart'))
        self.client.placeOrderFullResponse.assert_not_called()

    def test_invalid_order_uses_no_entry_permission(self):
        journal = self.journal()
        result = self.place(journal, request(quantity=66))
        self.assertIs(result.outcome, PlacementOutcome.NOT_SENT)
        self.assertIsNone(journal.state['entry_claim'])
        self.assertEqual(journal.state['orders'], {})
        self.client.placeOrderFullResponse.assert_not_called()
        self.assertIs(self.place(journal).outcome, PlacementOutcome.ACKNOWLEDGED)
        self.refresh.assert_not_called()

    def test_broker_view_must_confirm_the_slot_is_available(self):
        journal = self.journal()
        fields = dict(account_id='PAPER', as_of=AT, orders=(), positions=(), trades=())
        cases = (
            (None, 'current broker account'),
            (replace(self.view, account_id='OTHER'), 'current broker account'),
            (replace(self.view, as_of=AT + timedelta(seconds=1)), 'current broker account'),
            (replace(self.view, as_of=AT - timedelta(days=1)), 'current broker account'),
            (replace(self.view, trades=None), 'trade book is unavailable'),
            (BrokerAccountView.from_response(fields | {'orders': (
                {'orderid': 'working', 'status': 'open', 'filledshares': '0'},
            )}), 'unresolved orders'),
            (BrokerAccountView.from_response(fields | {'positions': (
                {'tradingsymbol': contract().symbol, 'symboltoken': contract().token,
                 'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': '65'},
            )}), 'open exposure'),
        )
        for view, reason in cases:
            with self.subTest(reason=reason, view=view), self.assertRaisesRegex(JournalError, reason):
                self.place(journal, account_view=lambda at: view)
        self.assertIsNone(journal.state['entry_claim'])
        self.client.placeOrderFullResponse.assert_not_called()

    def test_pre_send_journal_failure_never_calls_sdk(self):
        journal = self.journal()
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')), \
             self.assertRaisesRegex(JournalError, 'Journal write failed'):
            self.place(journal)
        self.client.placeOrderFullResponse.assert_not_called()
        self.assertTrue(journal.entry_block_reason())

    def test_failed_ack_write_leaves_committed_unknown_on_restart(self):
        journal = self.journal()
        acknowledgement = self.client.placeOrderFullResponse.return_value
        original_replace = os.replace

        def replace_before_send(source, target):
            if self.client.placeOrderFullResponse.called:
                raise OSError('Disk unavailable after dispatch')
            original_replace(source, target)

        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=replace_before_send):
            self.assertEqual(self.place(journal).order_id, acknowledgement['data']['orderid'])
        self.assertIn('Journal write failed', journal.entry_block_reason())
        journal.close()
        recovered = self.journal()
        self.assertEqual(recovered.state['orders']['entry-1']['phase'], 'UNKNOWN')
        self.assertTrue(recovered.blockers())
        self.client.placeOrderFullResponse.assert_called_once()

    def test_ack_ids_survive_restart_and_fill_resolver_owns_settlement(self):
        journal = self.journal()
        self.assertIs(self.place(journal).outcome, PlacementOutcome.ACKNOWLEDGED)
        journal.close()
        recovered = self.journal()
        saved = recovered.state['orders']['entry-1']
        self.assertEqual((saved['phase'], saved['order_id'], saved['unique_order_id']),
                         ('ACKNOWLEDGED', 'entry-order', 'entry-unique'))
        at = AT + timedelta(seconds=1)
        response = {
            'account_id': 'PAPER', 'as_of': at,
            'orders': ({'orderid': 'entry-order', 'status': 'cancelled', 'filledshares': '65'},),
            'positions': ({
                'tradingsymbol': contract().symbol, 'symboltoken': contract().token,
                'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': '65',
            },),
        }
        manager = Mock()
        manager.confirmed_executions = ()
        view = BrokerAccountView.from_response(response | {'trades': ()})
        self.assertEqual(apply_broker_executions(view, at, recovered, manager), (True, 0))
        self.assertTrue(recovered.blockers())
        manager.apply_confirmed_execution.assert_not_called()
        view = BrokerAccountView.from_response(response | {'trades': ({
                'orderid': 'entry-order', 'fillid': 'fill-1', 'tradingsymbol': contract().symbol,
                'exchange': 'NFO', 'producttype': 'INTRADAY', 'transactiontype': 'BUY',
                'fillsize': '65', 'fillprice': '199.95', 'filltime': '10:30:00',
        },)})
        manager.apply_confirmed_execution.return_value = True
        self.assertEqual(apply_broker_executions(view, at, recovered, manager), (False, 1))
        manager.apply_confirmed_execution.assert_called_once()
        self.assertEqual(recovered.blockers(), ())
        self.assertEqual(recovered.state['orders']['entry-1']['phase'], 'TERMINAL')

    def test_explicit_rejection_is_durable_without_a_broker_order_id(self):
        self.client.placeOrderFullResponse.return_value = {
            'status': False, 'errorcode': 'AB1009', 'data': None,
        }
        journal = self.journal()
        self.assertIs(self.place(journal).outcome, PlacementOutcome.REJECTED)
        journal.close()
        recovered = self.journal()
        saved = recovered.state['orders']['entry-1']
        self.assertEqual(saved['phase'], 'TERMINAL')
        self.assertIsNone(saved['order_id'])
        self.assertEqual(saved['placement_rejection']['error_code'], 'AB1009')
        self.assertEqual(recovered.blockers(), ())
        self.assertIn('already claimed', recovered.entry_block_reason())
        self.client.placeOrderFullResponse.assert_called_once()
        self.refresh.assert_not_called()

    def test_missing_duplicate_and_conflicting_evidence_keep_the_slot_blocked(self):
        journal = self.journal()
        self.client.placeOrderFullResponse.side_effect = TimeoutError
        self.assertIs(self.place(journal).outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        tag = journal.state['orders']['entry-1']['request']['tag']
        exact = recovery_row(tag)
        cases = (
            ((), 'awaiting the broker order tag'),
            ((recovery_row(None),), 'awaiting the broker order tag'),
            ((recovery_row('manual'),), 'awaiting the broker order tag'),
            ((recovery_row(tag + ' '),), 'awaiting the broker order tag'),
            ((exact, recovery_row(tag, orderid='other')), 'duplicate broker order tag'),
            *(((recovery_row(tag, **changes),), 'details could not verify') for changes in (
                {'orderid': 'null'}, {'transactiontype': 'SELL'}, {'quantity': '65'}, {'quantity': '130.5'},
                {'ordertype': 'MARKET'}, {'duration': 'IOC'}, {'producttype': 'DELIVERY'},
                {'symboltoken': None}, {'symboltoken': '99999'}, {'tradingsymbol': 'NIFTY'},
                {'updatetime': '03-Nov-2026 10:30:00'}, {'updatetime': '04-Nov-2026 11:00:00'},
                {'updatetime': 'unavailable'},
            )),
        )
        for rows, reason in cases:
            with self.subTest(rows=rows):
                view = self.snapshot(*rows)
                self.assertIn(reason, journal.recover_live_entry(view))
                self.assertIsNone(journal.state['orders']['entry-1']['order_id'])
                self.assertTrue(journal.blockers())
        earlier = replace(self.snapshot(exact), as_of=AT - timedelta(seconds=1))
        later = replace(self.snapshot(exact), as_of=AT + timedelta(days=1))
        for view in (earlier, later):
            self.assertIn('snapshot does not cover', journal.recover_live_entry(view))
        with self.assertRaisesRegex(JournalError, 'does not match'):
            journal.recover_live_entry(replace(self.snapshot(exact), account_id='OTHER'))
        with self.assertRaisesRegex(JournalError, 'already claimed'):
            self.place(journal, request(intent_id='second'))
        self.client.placeOrderFullResponse.assert_called_once()

    def snapshot(self, *orders):
        return BrokerAccountView.from_response({
            'account_id': 'PAPER', 'as_of': AT + timedelta(seconds=1),
            'positions': (), 'orders': orders, 'trades': (),
        })

    def test_recovered_link_must_be_durable_before_fill_processing(self):
        journal = self.journal()
        self.client.placeOrderFullResponse.return_value = {'status': True, 'data': None}
        self.assertIs(self.place(journal).outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        tag = journal.state['orders']['entry-1']['request']['tag']
        with self.assertLogs('myQuant.live.execution_journal', level='CRITICAL'), \
             patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('Disk unavailable')), \
             self.assertRaisesRegex(JournalError, 'Journal write failed'):
            journal.recover_live_entry(self.snapshot(recovery_row(tag)))
        self.assertIsNone(journal.state['orders']['entry-1']['order_id'])
        journal.close()
        recovered = self.journal()
        self.assertEqual(recovered.state['orders']['entry-1']['phase'], 'UNKNOWN')
        self.assertTrue(recovered.blockers())

    def test_older_unknown_record_with_a_caller_tag_stays_blocked(self):
        gateway = Mock()
        gateway.orders.return_value = ()
        gateway.account.return_value = AccountObservation(
            'PAPER', AT, (), FundsObservation(Decimal('28000'), Decimal(0), Decimal(0)))
        gateway.submit.side_effect = TimeoutError
        journal = self.journal()
        prior_tag = 'Q' + 'a' * 18
        with self.assertRaises(TimeoutError):
            journal.submit(gateway, request(tag=prior_tag))
        journal.close()
        recovered = self.journal()
        self.assertIn('no saved broker correlation tag',
                      recovered.recover_live_entry(self.snapshot(recovery_row(prior_tag))))
        self.assertTrue(recovered.blockers())


class LostBuyAcknowledgementEngineTests(EngineUpdateFixture, unittest.TestCase):
    def test_rate_limited_post_timeout_refresh_and_restart_recover_one_partial_fill(self):
        self.at = AT
        self.message()
        self.service._read_once()
        self.drain()
        last_read = self.service._last_read
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        options = dict(account_id='CLIENT', run_profile='STREAM_LIVE', authorization_id='test')
        journal = IntentJournal(Path(directory.name), **options)
        self.addCleanup(journal.close)
        self.trader.intent_journal = journal
        entry = request(account_id='CLIENT')
        config = self.trader.config
        config['instrument']['symbol'] = entry.contract.symbol
        runtime_cases.add_contract_snapshot(config)
        config['instrument']['token'] = entry.contract.token
        config['instrument']['contract_snapshot']['token'] = entry.contract.token
        config['instrument']['contract_snapshot']['expiry'] = entry.contract.expiry.isoformat()
        configure_market_timezone('Asia/Kolkata')
        frozen = validate_and_freeze_config(config)
        self.trader.position_manager = PositionManager(frozen, self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        sdk = Mock(side_effect=TimeoutError)
        adapter = AngelLimitPlacement(
            SimpleNamespace(placeOrderFullResponse=sdk), account_id='CLIENT', contract=entry.contract,
        )
        with patch('socket.socket.connect', side_effect=AssertionError('Recovery test must stay offline')):
            result = journal.submit_live_entry(
                adapter, entry, at=self.at, account_view=self.trader.broker_account_view,
                request_refresh=lambda: self.trader.source.request_account_refresh(force=True),
            )
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.assertEqual(self.read.call_count, 1)
        self.assertTrue(self.service._pending)

        journal.close()
        recovered = IntentJournal(Path(directory.name), **options)
        self.addCleanup(recovered.close)
        self.trader.intent_journal = recovered
        tag = recovered.state['orders'][entry.intent_id]['request']['tag']
        published = threading.Event()
        account_reads = []
        positions, orders, trades = (), (), ()

        def read(at):
            account_reads.append(time.monotonic())
            return dict(account_id='CLIENT', as_of=at, positions=positions, orders=orders, trades=trades)

        def publish(event):
            self.trader._enqueue_broker_update(event)
            published.set()

        self.read.side_effect = read
        self.service._callback = publish
        self.at += timedelta(seconds=1)
        worker = threading.Thread(target=self.service._reader_loop)
        worker.start()
        try:
            self.assertTrue(published.wait(4), 'No follow-up arrived after the placement timeout')
            self.assertGreaterEqual(account_reads[0] - last_read, 1.04)
            with self.assertLogs('myQuant.live.trader', level='WARNING') as logs:
                self.drain()
            self.assertIn('awaiting the broker order tag', ' '.join(logs.output))
            self.assertTrue(recovered.blockers())
            self.assertEqual(self.trader.position_manager.confirmed_executions, ())

            orders = (recovery_row(tag),)
            positions = ({
                'tradingsymbol': entry.contract.symbol, 'symboltoken': entry.contract.token,
                'exchange': 'NFO', 'producttype': 'INTRADAY', 'netqty': '65',
            },)
            trades = ({
                'orderid': 'entry-order', 'fillid': 'fill-1', 'tradingsymbol': entry.contract.symbol,
                'exchange': 'NFO', 'producttype': 'INTRADAY', 'transactiontype': 'BUY',
                'fillsize': '65', 'fillprice': '199.95', 'filltime': '10:30:00',
            },)
            for _ in range(2):
                self.at += timedelta(seconds=1)
                published.clear()
                self.service.request_refresh(force=True)
                self.assertTrue(published.wait(4), 'Broker snapshot was not published')
                self.drain()
                fills = self.trader.position_manager.confirmed_executions
                self.assertEqual([(fill.fill_id, fill.quantity) for fill in fills], [('fill-1', 65)])
                evidence = json.loads(recovered.path.read_text(encoding='utf-8'))['orders'][entry.intent_id]
                self.assertEqual((evidence['order_id'], evidence['unique_order_id'], evidence['phase']),
                                 ('entry-order', 'entry-unique', 'ACKNOWLEDGED'))
                self.assertIn('Broker reports open exposure', self.trader._completion_blockers(self.at))
            self.assertIsNone(self.trader.broker_account_status(self.at).blocker)
            self.assertEqual(len(account_reads), 3)
        finally:
            self.service._stop.set()
            self.service._wake.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        sdk.assert_called_once()
        self.assertEqual(sdk.call_args.args[0]['ordertag'], tag)

