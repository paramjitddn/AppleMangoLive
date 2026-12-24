"""Confirmed-execution acceptance cases using the actual isolated provider."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

from myQuant.live.execution_contract import Fill, OrderKind, OrderStatus, Side
from myQuant.live.execution_updates import ExecutionReconciliationRequired
from myQuant.live.paper_executor import PaperExecutor
from myQuant.tests.test_execution_contract import AT, contract, request
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults


def at(seconds: float):
    return AT + timedelta(seconds=seconds)


class ConfirmedExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))
        self.entry = self.provider.submit(request())

    def execution(self, order, fill_id='confirmed-1', quantity=65, price=199, seconds=1):
        return Fill(fill_id, order.order_id, order.request.account_id, order.request.contract,
                    order.request.side, quantity, price, at(seconds))

    def cancel_confirmed(self, order_id, when, *, filled_quantity=None):
        """Fixture: deliver both request and explicit final cancellation count."""
        self.provider.cancel(order_id, when)
        if filled_quantity is None:
            filled_quantity = self.provider.get_order(order_id).filled_quantity
        return self.provider.confirm_cancel(order_id, when, filled_quantity=filled_quantity)

    def bought(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1))

    def sell(self, *, quantity=130, seconds=2, intent='exit', **changes):
        return self.provider.submit(request(intent_id=intent, side=Side.SELL, quantity=quantity,
                                            limit_price=202, created_at=at(seconds), **changes))

    def snapshot(self, seconds=20):
        return (self.provider.account(at(seconds)), self.provider.orders(), self.provider.fills())

    def test_partial_entry_posts_only_confirmed_quantity_and_keeps_remaining_cash_reserved(self) -> None:
        order = self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        account = self.provider.account(at(1))
        self.assertEqual(order.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual((order.filled_quantity, order.remaining_quantity), (65, 65))
        self.assertEqual(account.positions[0].quantity, 65)
        self.assertEqual(account.positions[0].average_price, 199)
        self.assertEqual((account.funds.cash, account.funds.reserved, account.funds.available),
                         (Decimal('87035.57363621'), Decimal('13005.855642'), Decimal('74029.71799421')))
        self.assertEqual(account.funds.charges_paid, Decimal('29.42636379'))
        second = self.provider.submit(request(intent_id='another', created_at=at(1)))
        self.assertEqual(second.status, OrderStatus.REJECTED)

    def test_weighted_average_need_not_be_a_tick_multiple(self) -> None:
        self.provider.fill(self.entry.order_id, '199.95', at(1), quantity=65)
        order = self.provider.fill(self.entry.order_id, 200, at(2))
        account = self.provider.account(at(2))
        self.assertEqual(order.status, OrderStatus.FILLED)
        self.assertEqual(order.average_price, Decimal('199.975'))
        self.assertEqual(account.positions[0].average_price, Decimal('199.975'))
        self.assertEqual(account.funds.cash, Decimal('73967.9401799105'))
        self.assertEqual(account.funds.charges_paid, Decimal('35.3098200895'))
        self.assertEqual(account.funds.reserved, 0)

    def test_cancel_partial_entry_releases_only_unfilled_reservation(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        order = self.cancel_confirmed(self.entry.order_id, at(2))
        account = self.provider.account(at(2))
        self.assertEqual((order.status, order.filled_quantity, order.remaining_quantity, order.released_quantity),
                         (OrderStatus.CANCELLED, 65, 0, 65))
        self.assertEqual(account.positions[0].quantity, 65)
        self.assertEqual(account.funds.cash, Decimal('87035.57363621'))
        self.assertEqual(account.funds.reserved, 0)
        self.assertEqual(account.funds.charges_paid, Decimal('29.42636379'))
        self.assertEqual(self.provider.submit(request(intent_id='new', created_at=at(3))).status,
                         OrderStatus.REJECTED)

    def test_tp2_full_remainder_order_stays_open_until_its_last_fill(self) -> None:
        self.bought()
        order = self.sell()
        partial = self.provider.fill(order.order_id, 202, at(3), quantity=65)
        account = self.provider.account(at(3))
        self.assertEqual(partial.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(account.positions[0].quantity, 65)
        self.assertEqual(account.funds.realized_gross_pnl, 195)
        self.assertEqual(self.sell(quantity=65, seconds=3, intent='duplicate-exit').status,
                         OrderStatus.REJECTED)
        complete = self.provider.fill(order.order_id, 203, at(4))
        final = self.provider.account(at(4))
        self.assertEqual(complete.status, OrderStatus.FILLED)
        self.assertEqual(final.positions, ())
        self.assertEqual(final.funds.cash, Decimal('100345.59184737'))
        self.assertEqual(final.funds.realized_gross_pnl, 455)
        self.assertEqual(final.funds.charges_paid, Decimal('109.40815263'))

    def test_cumulative_commission_can_cross_the_minimum_during_one_order(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['risk'].update(commission_percent=.1, commission_per_trade=20, stt_percent=0,
                              exchange_charges_percent=0, gst_percent=0,
                              ipft_percent=0, sebi_charges_percent=0, stamp_duty_percent=0)
        provider = PaperExecutor(config)
        order = provider.submit(request())
        provider.fill(order.order_id, 199, at(1), quantity=65)
        partial = provider.account(at(1)).funds
        self.assertEqual((partial.charges_paid, partial.reserved), (20, Decimal('13005.935')))
        provider.fill(order.order_id, 200, at(2))
        filled = provider.account(at(2)).funds
        self.assertEqual((filled.charges_paid, filled.reserved), (Decimal('25.935'), 0))

    def test_cancel_partial_exit_keeps_exposure_and_releases_exit_reservation(self) -> None:
        self.bought()
        order = self.sell()
        self.provider.fill(order.order_id, 202, at(3), quantity=65)
        cancelled = self.cancel_confirmed(order.order_id, at(4))
        self.assertEqual((cancelled.filled_quantity, cancelled.released_quantity), (65, 65))
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 65)
        self.assertEqual(self.sell(quantity=65, seconds=5, intent='replacement').status, OrderStatus.OPEN)

    def test_duplicate_execution_does_not_post_or_advance_clock(self) -> None:
        event = self.execution(self.entry)
        self.provider.apply_execution(event, observed_at=at(2))
        before = self.snapshot()
        self.provider.apply_execution(event, observed_at=at(100))
        self.provider.apply_execution(event, observed_at=at(1))
        self.assertEqual(self.snapshot(), before)
        self.provider.fill(self.entry.order_id, 200, at(3))
        self.assertEqual(len(self.provider.fills()), 2)

    def test_old_duplicate_returns_latest_order_without_reposting(self) -> None:
        event = self.execution(self.entry)
        self.provider.apply_execution(event, observed_at=at(1))
        complete = self.provider.fill(self.entry.order_id, 200, at(2))
        before = self.snapshot()
        self.assertEqual(self.provider.apply_execution(event, observed_at=at(3)), complete)
        self.assertEqual(self.snapshot(), before)

    def test_new_execution_with_stale_receipt_requires_reconciliation(self) -> None:
        self.provider.apply_execution(self.execution(self.entry, seconds=2), observed_at=at(3))
        before = self.snapshot()
        with self.assertRaisesRegex(ExecutionReconciliationRequired, 'predates provider state'):
            self.provider.apply_execution(self.execution(self.entry, fill_id='new', seconds=1),
                                          observed_at=at(2))
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.provider.reconciliation_required)

    def test_conflicting_execution_identity_is_rejected_atomically(self) -> None:
        event = self.execution(self.entry)
        self.provider.apply_execution(event, observed_at=at(1))
        before = self.snapshot()
        for changes in ({'price': 198}, {'quantity': 130}, {'executed_at': at(0.5)},
                        {'account_id': 'OTHER'}):
            with self.subTest(changes=changes), self.assertRaises(ExecutionReconciliationRequired):
                self.provider.apply_execution(replace(event, **changes), observed_at=at(2))
            self.assertEqual(self.snapshot(), before)

    def test_fill_identity_is_scoped_to_order(self) -> None:
        entry = self.execution(self.entry, fill_id='1', quantity=130)
        self.provider.apply_execution(entry, observed_at=at(1))
        sell = self.sell()
        self.provider.apply_execution(self.execution(sell, fill_id='1', quantity=130, price=202, seconds=3),
                                      observed_at=at(3))
        self.assertEqual(len(self.provider.fills()), 2)
        self.assertEqual(self.provider.account(at(3)).positions, ())

    def test_delayed_pre_cancel_entry_fills_reconcile_the_final_execution_count(self) -> None:
        self.cancel_confirmed(self.entry.order_id, at(2), filled_quantity=130)
        first = self.execution(self.entry, seconds=1)
        order = self.provider.apply_execution(first, observed_at=at(3))
        self.assertEqual((order.status, order.filled_quantity, order.remaining_quantity, order.released_quantity),
                         (OrderStatus.PARTIALLY_FILLED, 65, 65, 0))
        self.assertEqual(self.provider.account(at(3)).positions[0].quantity, 65)
        final = self.provider.apply_execution(self.execution(self.entry, fill_id='late-2', seconds=1.5),
                                              observed_at=at(4))
        self.assertEqual(final.status, OrderStatus.FILLED)
        self.assertEqual(final.released_quantity, 0)
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 130)

    def test_execution_after_confirmed_cancellation_is_a_contradiction(self) -> None:
        self.cancel_confirmed(self.entry.order_id, at(2))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(self.entry, seconds=3), observed_at=at(4))
        self.assertEqual(self.snapshot(), before)

    def test_late_update_does_not_move_the_original_cancellation_boundary(self) -> None:
        self.cancel_confirmed(self.entry.order_id, at(2), filled_quantity=130)
        self.provider.apply_execution(self.execution(self.entry), observed_at=at(3))
        before = self.snapshot()
        with self.assertRaisesRegex(ExecutionReconciliationRequired, 'after confirmed cancellation'):
            self.provider.apply_execution(
                self.execution(self.entry, fill_id='after-cancel', seconds=2.5), observed_at=at(4))
        self.assertEqual(self.snapshot(), before)

    def test_delayed_pre_cancel_exit_fill_reduces_actual_exposure(self) -> None:
        self.bought()
        sell = self.sell()
        self.cancel_confirmed(sell.order_id, at(4), filled_quantity=65)
        result = self.provider.apply_execution(self.execution(sell, price=202, seconds=3), observed_at=at(5))
        self.assertEqual((result.status, result.filled_quantity, result.released_quantity),
                         (OrderStatus.CANCELLED, 65, 65))
        self.assertEqual(self.provider.account(at(5)).positions[0].quantity, 65)
        self.assertEqual(self.provider.account(at(5)).funds.realized_gross_pnl, 195)

    def test_buy_executions_can_arrive_out_of_execution_time_order(self) -> None:
        self.provider.apply_execution(self.execution(self.entry, fill_id='later', price=200, seconds=2),
                                      observed_at=at(3))
        result = self.provider.apply_execution(self.execution(self.entry, fill_id='earlier', price=199, seconds=1),
                                               observed_at=at(4))
        self.assertEqual(result.average_price, Decimal('199.5'))
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 130)

    def test_sell_executions_can_arrive_out_of_execution_time_order(self) -> None:
        self.bought()
        sell = self.sell()
        self.provider.apply_execution(self.execution(sell, fill_id='later', price=204, seconds=4),
                                      observed_at=at(5))
        self.provider.apply_execution(self.execution(sell, fill_id='earlier', price=202, seconds=3),
                                      observed_at=at(6))
        self.assertEqual(self.provider.account(at(6)).funds.realized_gross_pnl, 520)
        self.assertEqual(self.provider.account(at(6)).positions, ())

    def test_flat_exposure_does_not_release_slot_with_entry_still_outstanding(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        sell = self.sell(quantity=65)
        self.provider.fill(sell.order_id, 202, at(3))
        self.assertEqual(self.provider.account(at(3)).positions, ())
        self.assertEqual(self.provider.submit(request(intent_id='new-entry', created_at=at(4))).status,
                         OrderStatus.REJECTED)
        self.provider.fill(self.entry.order_id, 199, at(5))
        self.assertEqual(self.provider.account(at(5)).positions[0].quantity, 65)

    def test_delayed_buy_cannot_silently_rewrite_realized_cost_basis(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        sell = self.sell(quantity=65)
        self.provider.fill(sell.order_id, 202, at(3))
        self.cancel_confirmed(self.entry.order_id, at(4), filled_quantity=130)
        before = self.snapshot()
        with self.assertRaisesRegex(ExecutionReconciliationRequired, 'cost basis'):
            self.provider.apply_execution(self.execution(self.entry, seconds=2), observed_at=at(5))
        self.assertEqual(self.snapshot(), before)

    def test_delayed_sell_cannot_silently_rewrite_realized_cost_basis(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        sell = self.sell(quantity=65)
        self.provider.fill(self.entry.order_id, 200, at(3))
        before = self.snapshot()
        with self.assertRaisesRegex(ExecutionReconciliationRequired, 'cost basis'):
            self.provider.apply_execution(self.execution(sell, price=202, seconds=2.5), observed_at=at(4))
        self.assertEqual(self.snapshot(), before)

    def test_late_exit_cannot_be_applied_to_a_new_position_in_same_contract(self) -> None:
        self.bought()
        old = self.sell(quantity=65)
        self.cancel_confirmed(old.order_id, at(3))
        actual = self.sell(seconds=4, intent='actual-exit')
        self.provider.fill(actual.order_id, 202, at(4))
        new = self.provider.submit(request(intent_id='new-entry', created_at=at(5)))
        self.provider.fill(new.order_id, 199, at(5))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(old, price=202, seconds=2.5), observed_at=at(6))
        self.assertEqual(self.snapshot(), before)

    def test_late_entry_cannot_conflict_with_another_pending_entry(self) -> None:
        self.cancel_confirmed(self.entry.order_id, at(2))
        self.provider.submit(request(intent_id='new-entry', created_at=at(3)))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(self.entry), observed_at=at(4))
        self.assertEqual(self.snapshot(), before)

    def test_late_exit_cannot_leave_replacement_sell_overreserved(self) -> None:
        self.bought()
        old = self.sell()
        self.cancel_confirmed(old.order_id, at(4))
        self.sell(seconds=5, intent='replacement')
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(old, price=202, seconds=3), observed_at=at(6))
        self.assertEqual(self.snapshot(), before)

    def test_invalid_execution_quantities_and_prices_leave_all_records_unchanged(self) -> None:
        before = self.snapshot()
        for quantity in (0, -65, True, 65.5, 66, 195):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                self.provider.fill(self.entry.order_id, 199, at(1), quantity=quantity)
            self.assertEqual(self.snapshot(), before)
        for price in ('NaN', '199.01', 201):
            with self.subTest(price=price), self.assertRaises(ValueError):
                self.provider.fill(self.entry.order_id, price, at(1), quantity=65)
            self.assertEqual(self.snapshot(), before)

    def test_unknown_or_mismatched_execution_is_rejected_without_posting(self) -> None:
        original = self.execution(self.entry)
        before = self.snapshot()
        for changes in ({'order_id': 'unknown'}, {'account_id': 'OTHER'}, {'side': Side.SELL},
                        {'contract': contract(token='other')}, {'executed_at': at(-1)}):
            with self.subTest(changes=changes), self.assertRaises(ExecutionReconciliationRequired):
                self.provider.apply_execution(replace(original, **changes), observed_at=at(2))
            self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(original, observed_at=at(0))
        self.assertEqual(self.snapshot(), before)

    def test_reconciliation_error_blocks_new_entry_even_when_flat(self) -> None:
        self.cancel_confirmed(self.entry.order_id, at(2))
        event = replace(self.execution(self.entry), order_id='unknown-order')
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(event, observed_at=at(3))
        self.assertTrue(self.provider.reconciliation_required)
        order = self.provider.submit(request(intent_id='after-error', created_at=at(4)))
        self.assertEqual(order.status, OrderStatus.REJECTED)
        self.assertIn('reconciliation', order.reason)
        self.assertEqual(self.provider.account(at(4)).positions, ())

    def test_reconciliation_halt_does_not_prevent_reducing_known_exposure(self) -> None:
        self.bought()
        existing = self.provider.fills()[0]
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(replace(existing, price=198), observed_at=at(2))
        sell = self.sell()
        self.assertEqual(sell.status, OrderStatus.OPEN)
        self.provider.fill(sell.order_id, 202, at(3))
        self.assertEqual(self.provider.account(at(3)).positions, ())
        self.assertTrue(self.provider.reconciliation_required)
        self.assertEqual(self.provider.submit(request(intent_id='after-flat', created_at=at(4))).status,
                         OrderStatus.REJECTED)

    def test_new_fill_cannot_overfill_a_partial_or_completed_order(self) -> None:
        self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(self.entry, quantity=130, seconds=2), observed_at=at(2))
        self.assertEqual(self.snapshot(), before)
        self.provider.fill(self.entry.order_id, 199, at(2))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.apply_execution(self.execution(self.entry, seconds=3), observed_at=at(3))
        self.assertEqual(self.snapshot(), before)

    def test_partial_stop_requires_trigger_and_respects_limit_on_gap(self) -> None:
        self.bought()
        stop = self.provider.submit(request(intent_id='stop', side=Side.SELL, created_at=at(2),
                                           kind=OrderKind.STOP_LIMIT, trigger_price=188, limit_price=187))
        with self.assertRaises(ValueError):
            self.provider.fill(stop.order_id, 187, at(3), quantity=65)
        self.provider.trigger(stop.order_id, 185, at(3))
        with self.assertRaises(ValueError):
            self.provider.fill(stop.order_id, 185, at(4), quantity=65)
        partial = self.provider.fill(stop.order_id, 187, at(4), quantity=65)
        self.assertEqual(partial.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 65)
        self.provider.fill(stop.order_id, 187, at(5))
        self.assertEqual(self.provider.account(at(5)).positions, ())

    def test_confirmed_stop_execution_can_arrive_without_intermediate_trigger_update(self) -> None:
        self.bought()
        stop = self.provider.submit(request(intent_id='stop', side=Side.SELL, created_at=at(2),
                                           kind=OrderKind.STOP_LIMIT, trigger_price=188, limit_price=187))
        result = self.provider.apply_execution(self.execution(stop, price=187, seconds=3), observed_at=at(4))
        self.assertEqual(result.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 65)

    def test_driver_does_not_reuse_a_previously_received_fill_id(self) -> None:
        event = self.execution(self.entry, fill_id=f'{self.entry.order_id}-F2')
        self.provider.apply_execution(event, observed_at=at(1))
        self.provider.fill(self.entry.order_id, 199, at(2))
        self.assertEqual(len({fill.fill_id for fill in self.provider.fills()}), 2)

    def test_partial_fill_replay_and_exit_are_offline(self) -> None:
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')), \
             patch('requests.sessions.Session.request', side_effect=AssertionError('HTTP forbidden')), \
             patch.dict('sys.modules', {'SmartApi': None, 'myQuant.live.broker_adapter': None}):
            event = self.execution(self.entry)
            self.provider.apply_execution(event, observed_at=at(1))
            self.provider.apply_execution(event, observed_at=at(2))
            self.cancel_confirmed(self.entry.order_id, at(3))
            sell = self.sell(quantity=65, seconds=4)
            self.provider.fill(sell.order_id, 202, at(5))
            self.assertEqual(self.provider.account(at(5)).positions, ())


if __name__ == '__main__':
    unittest.main()
