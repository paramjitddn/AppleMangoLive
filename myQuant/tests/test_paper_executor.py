from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

from myQuant.live.execution_contract import ExecutionGateway, OrderKind, OrderStatus, Side
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.profiles.file_paper import build_executor as file_executor
from myQuant.live.profiles.stream_paper import build_executor as stream_executor
from myQuant.live.profiles.stream_live import build_executor as live_executor
from myQuant.tests.test_execution_contract import AT, ENTRY_CASH_HOLD, request
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class PaperExecutorTests(unittest.TestCase):
    def setUp(self):
        self.config = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.executor = PaperExecutor(self.config)

    def buy(self):
        order = self.executor.submit(request())
        return self.executor.fill(order.order_id, 199, AT + timedelta(seconds=1))

    def test_acknowledgement_reserves_funds_without_creating_a_position(self):
        order = self.executor.submit(request())
        self.assertEqual(order.status, OrderStatus.OPEN)
        self.assertIsNone(order.average_price)
        self.assertEqual(self.executor.fills(), ())
        account = self.executor.account(AT)
        self.assertEqual(account.positions, ())
        self.assertEqual(account.funds.cash, Decimal(100000))
        self.assertEqual(account.funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(account.funds.available, Decimal('73964.688716'))
        self.assertEqual(account.funds.charges_paid, 0)

    def test_full_buy_then_sell_reconciles_cash_positions_and_executions(self):
        entry = self.buy()
        at = AT + timedelta(seconds=2)
        account = self.executor.account(at)
        self.assertEqual(account.positions[0].quantity, 130)
        self.assertEqual(account.positions[0].average_price, 199)
        self.assertEqual(account.funds.reserved, 0)
        sell = self.executor.submit(request(intent_id='exit-1', side=Side.SELL,
                                            limit_price=202, created_at=at))
        self.assertEqual(self.executor.account(at).positions[0].quantity, 130)
        complete = self.executor.fill(sell.order_id, 203, at)
        final = self.executor.account(at)
        self.assertEqual(complete.status, OrderStatus.FILLED)
        self.assertEqual(final.positions, ())
        self.assertEqual(final.funds.cash, Decimal('100410.46701916'))
        self.assertEqual(final.funds.realized_gross_pnl, 520)
        self.assertEqual(final.funds.charges_paid, Decimal('109.53298084'))
        self.assertEqual(final.funds.cash, 100000 + final.funds.realized_gross_pnl - final.funds.charges_paid)
        self.assertEqual(len(self.executor.fills()), 2)
        self.assertEqual(entry.request.intent_id, 'entry-1')

    def test_whole_order_reduction_can_leave_a_position(self):
        self.buy()
        at = AT + timedelta(seconds=2)
        sell = self.executor.submit(request(intent_id='tp1', side=Side.SELL,
                                            quantity=65, limit_price=202, created_at=at))
        self.executor.fill(sell.order_id, 202, at)
        self.assertEqual(self.executor.account(at).positions[0].quantity, 65)

    def test_invalid_and_unaffordable_orders_are_rejected_without_reservations(self):
        for changes in [dict(quantity=66), dict(kind=OrderKind.MARKET), dict(limit_price=2000), dict(side=Side.SELL)]:
            with self.subTest(changes=changes):
                executor = PaperExecutor(self.config)
                order = executor.submit(request(**changes))
                self.assertEqual(order.status, OrderStatus.REJECTED)
                self.assertTrue(order.reason)
                self.assertEqual(executor.account(AT).funds.available, 100000)
                self.assertEqual(executor.fills(), ())

    def test_pending_entry_and_open_exposure_occupy_the_slot(self):
        first = self.executor.submit(request())
        second = self.executor.submit(request(intent_id='entry-2'))
        self.assertEqual(second.status, OrderStatus.REJECTED)
        self.executor.fill(first.order_id, 200, AT)
        self.assertEqual(self.executor.submit(request(intent_id='entry-3')).status, OrderStatus.REJECTED)

    def test_buy_can_afford_premium_but_not_charges(self) -> None:
        self.config['capital']['dummy_capital'] = 26000
        executor = PaperExecutor(self.config)
        order = executor.submit(request())
        self.assertEqual(order.status, OrderStatus.REJECTED)
        self.assertIn('Insufficient simulated funds', order.reason)
        funds = executor.account(AT).funds
        self.assertEqual((funds.cash, funds.reserved, funds.charges_paid), (26000, 0, 0))

    def test_sell_can_close_even_if_charges_exceed_cash_and_proceeds(self) -> None:
        self.config['risk'].update(commission_percent=0, commission_per_trade=20, stt_percent=0,
                                   exchange_charges_percent=0, gst_percent=0,
                                   ipft_percent=0, sebi_charges_percent=0, stamp_duty_percent=0)
        self.config['capital']['dummy_capital'] = 13020
        executor = PaperExecutor(self.config)
        buy = executor.submit(request(quantity=65))
        executor.fill(buy.order_id, 200, AT)
        at = AT + timedelta(seconds=1)
        sell = executor.submit(request(intent_id='flatten', side=Side.SELL, quantity=65,
                                       limit_price='.05', created_at=at))
        executor.fill(sell.order_id, '.05', at)
        account = executor.account(at)
        self.assertEqual(account.positions, ())
        self.assertEqual((account.funds.cash, account.funds.available, account.funds.charges_paid),
                         (Decimal('-16.75'), 0, 40))
        self.assertEqual(executor.submit(request(intent_id='new', created_at=at)).status, OrderStatus.REJECTED)

    def test_working_sells_reserve_exposure(self):
        self.buy()
        at = AT + timedelta(seconds=2)
        first = self.executor.submit(request(intent_id='stop', side=Side.SELL, created_at=at))
        second = self.executor.submit(request(intent_id='target', side=Side.SELL, created_at=at))
        self.assertEqual(first.status, OrderStatus.OPEN)
        self.assertEqual(second.status, OrderStatus.REJECTED)

    def test_cancel_releases_reservations_and_is_idempotent(self):
        order = self.executor.submit(request())
        pending = self.executor.cancel(order.order_id, AT)
        self.assertTrue(pending.cancel_requested)
        self.assertEqual(self.executor.account(AT).funds.reserved, ENTRY_CASH_HOLD)
        cancelled = self.executor.confirm_cancel(order.order_id, AT, filled_quantity=0)
        self.assertEqual(cancelled.status, OrderStatus.CANCELLED)
        self.assertEqual(self.executor.cancel(order.order_id, AT), cancelled)
        self.assertEqual(self.executor.account(AT).funds.available, 100000)
        self.assertEqual(self.executor.account(AT).funds.charges_paid, 0)
        self.assertEqual(self.executor.submit(request(intent_id='entry-2')).status, OrderStatus.OPEN)
        with self.assertRaises(ValueError):
            self.executor.fill(order.order_id, 200, AT)

    def test_intent_replay_returns_original_result_and_rejects_payload_changes(self):
        order = self.executor.submit(request())
        self.assertEqual(self.executor.submit(request()), order)
        self.assertEqual(len(self.executor.orders()), 1)
        with self.assertRaises(ValueError):
            self.executor.submit(request(quantity=65))
        with self.assertRaises(ValueError):
            self.executor.submit(request(account_id='OTHER'))

    def test_stop_triggers_without_inventing_a_gap_fill(self):
        self.buy()
        at = AT + timedelta(seconds=2)
        stop = self.executor.submit(request(intent_id='bsl', side=Side.SELL, kind=OrderKind.STOP_LIMIT,
                                            limit_price=187, trigger_price=188, created_at=at))
        self.assertEqual(stop.status, OrderStatus.TRIGGER_PENDING)
        with self.assertRaises(ValueError):
            self.executor.fill(stop.order_id, 187.5, at)
        with self.assertRaises(ValueError):
            self.executor.trigger(stop.order_id, 189, at)
        self.executor.trigger(stop.order_id, 185, at)
        with self.assertRaises(ValueError):
            self.executor.fill(stop.order_id, 185, at)
        self.assertEqual(self.executor.account(at).positions[0].quantity, 130)
        self.executor.fill(stop.order_id, 187, at)
        self.assertEqual(self.executor.account(at).positions, ())

    def test_invalid_fills_are_atomic_and_repeat_fill_cannot_duplicate_pnl(self):
        order = self.executor.submit(request())
        for price in [201, 199.01, 'NaN']:
            with self.subTest(price=price), self.assertRaises(ValueError):
                self.executor.fill(order.order_id, price, AT)
            self.assertEqual(self.executor.account(AT).positions, ())
            self.assertEqual(self.executor.account(AT).funds.reserved, ENTRY_CASH_HOLD)
        self.executor.fill(order.order_id, 200, AT)
        with self.assertRaises(ValueError):
            self.executor.fill(order.order_id, 200, AT)
        self.assertEqual(len(self.executor.fills()), 1)

    def test_orders_cannot_fill_next_day_or_backwards_in_time(self):
        order = self.executor.submit(request())
        for at in [AT - timedelta(seconds=1), AT + timedelta(days=1)]:
            with self.subTest(at=at), self.assertRaises(ValueError):
                self.executor.fill(order.order_id, 200, at)

    def test_accepted_entry_can_fill_after_the_new_entry_cutoff(self):
        at = AT.replace(hour=9, minute=49)
        order = self.executor.submit(request(created_at=at))
        self.executor.fill(order.order_id, 200, at + timedelta(minutes=2))
        self.assertEqual(len(self.executor.fills()), 1)

    def test_paper_factories_use_the_same_protocol_and_live_remains_locked(self):
        frozen = validate_and_freeze_config(self.config)
        self.assertIsInstance(file_executor(frozen), ExecutionGateway)
        stream_config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        self.assertIsInstance(stream_executor(stream_config), ExecutionGateway)
        with self.assertRaises(RuntimeError):
            live_executor({}).preflight()
        with self.assertRaises(ValueError):
            PaperExecutor(create_config_from_defaults(RunProfile.STREAM_LIVE))

    def test_paper_lifecycle_cannot_use_network_or_real_order_methods(self):
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')) as socket_call, \
             patch('requests.sessions.Session.request', side_effect=AssertionError('HTTP forbidden')) as http_call, \
             patch.dict('sys.modules', {'SmartApi': None, 'myQuant.live.broker_adapter': None}):
            self.buy()
            at = AT + timedelta(seconds=2)
            sell = self.executor.submit(request(intent_id='exit', side=Side.SELL, created_at=at))
            self.executor.fill(sell.order_id, 200, at)
            self.assertEqual(self.executor.account(at).positions, ())
            socket_call.assert_not_called()
            http_call.assert_not_called()
