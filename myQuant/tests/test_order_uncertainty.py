"""Small request/outcome workflow; real provider, no broker or retry worker."""
from dataclasses import replace
from datetime import timedelta
import unittest
from unittest.mock import patch

from myQuant.live.execution_contract import Fill, OrderKind, OrderStatus, Side
from myQuant.live.execution_updates import ExecutionReconciliationRequired
from myQuant.live.paper_executor import PaperExecutor
from myQuant.tests.test_execution_contract import AT, ENTRY_CASH_HOLD, request
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults


def at(seconds):
    return AT + timedelta(seconds=seconds)


class OrderUncertaintyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = PaperExecutor(create_config_from_defaults(RunProfile.FILE_PAPER))

    def event(self, order, *, quantity=65, seconds=1, fill_id='trade-1', price=199):
        return Fill(fill_id, order.order_id, order.request.account_id, order.request.contract,
                    order.request.side, quantity, price, at(seconds))

    def entry(self, unknown=False):
        return self.provider.submit(request(), outcome_unknown=unknown)

    def another_entry(self, seconds=10):
        return self.provider.submit(request(intent_id='another-entry', created_at=at(seconds)))

    def snapshot(self):
        return self.provider.account(at(20)), self.provider.orders(), self.provider.fills()

    def test_unknown_submission_reserves_cash_and_slot_without_inventing_exposure(self) -> None:
        order = self.entry(unknown=True)
        self.assertEqual(order.status, OrderStatus.SUBMISSION_UNKNOWN)
        self.assertTrue(order.working)
        self.assertEqual(self.provider.account(AT).positions, ())
        self.assertEqual(self.provider.account(AT).funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(self.another_entry().status, OrderStatus.REJECTED)

    def test_invalid_local_request_is_rejected_before_unknown_outcome_is_possible(self) -> None:
        order = self.provider.submit(request(quantity=66), outcome_unknown=True)
        self.assertEqual(order.status, OrderStatus.REJECTED)
        self.assertEqual(self.provider.account(AT).funds.reserved, 0)
        with self.assertRaises(ValueError):
            self.provider.submit(request(intent_id='bad-flag'), outcome_unknown=1)
        self.assertEqual(self.another_entry().status, OrderStatus.OPEN)

    def test_repeating_unknown_intent_returns_same_order_without_resubmission(self) -> None:
        order = self.entry(unknown=True)
        self.assertEqual(self.provider.submit(request()), order)
        self.assertEqual(self.provider.submit(request(), outcome_unknown=True), order)
        self.assertEqual(len(self.provider.orders()), 1)
        with self.assertRaises(ValueError):
            self.provider.submit(request(quantity=65))

    def test_definitive_rejection_releases_unknown_submission(self) -> None:
        order = self.entry(unknown=True)
        rejected = self.provider.resolve_submission(order.order_id, at(1), accepted=False, reason='Definitive rejection')
        self.assertEqual(rejected.status, OrderStatus.REJECTED)
        self.assertEqual(self.provider.account(at(1)).funds.reserved, 0)
        self.assertEqual(self.provider.submit(request()), rejected)
        self.assertEqual(self.another_entry().status, OrderStatus.OPEN)

    def test_acceptance_keeps_existing_reservation_without_creating_fill(self) -> None:
        order = self.entry(unknown=True)
        accepted = self.provider.resolve_submission(order.order_id, at(1), accepted=True)
        self.assertEqual(accepted.status, OrderStatus.OPEN)
        self.assertEqual(self.provider.account(at(1)).funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(self.provider.fills(), ())

    def test_fill_proves_acceptance_before_submission_ack_arrives(self) -> None:
        order = self.entry(unknown=True)
        partial = self.provider.apply_execution(self.event(order), observed_at=at(2))
        self.assertEqual(partial.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(self.provider.resolve_submission(order.order_id, at(3), accepted=True), partial)
        self.assertEqual(self.provider.account(at(3)).positions[0].quantity, 65)
        self.assertFalse(self.provider.reconciliation_required)

    def test_rejection_cannot_overwrite_confirmed_fill(self) -> None:
        order = self.entry(unknown=True)
        self.provider.apply_execution(self.event(order), observed_at=at(1))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.resolve_submission(order.order_id, at(2), accepted=False, reason='Conflicting rejection')
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.provider.reconciliation_required)

    def test_cancel_request_keeps_reservation_and_does_not_claim_cancelled(self) -> None:
        order = self.entry()
        pending = self.provider.cancel(order.order_id, at(1))
        self.assertEqual(pending.status, OrderStatus.OPEN)
        self.assertTrue(pending.cancel_requested)
        self.assertEqual(self.provider.cancel(order.order_id, at(2)), pending)
        self.assertEqual(self.provider.account(at(2)).funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(self.another_entry().status, OrderStatus.REJECTED)

    def test_confirmed_zero_fill_cancel_releases_slot(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        done = self.provider.confirm_cancel(order.order_id, at(2), filled_quantity=0)
        self.assertEqual(done.status, OrderStatus.CANCELLED)
        self.assertFalse(done.cancel_requested)
        self.assertEqual(done.cancel_confirmed_filled_quantity, 0)
        self.assertEqual(self.provider.account(at(2)).funds.reserved, 0)
        self.assertEqual(self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=0), done)
        self.assertEqual(self.another_entry().status, OrderStatus.OPEN)

    def test_unknown_entry_can_be_cancelled_without_an_automatic_retry(self) -> None:
        order = self.entry(unknown=True)
        pending = self.provider.cancel(order.order_id, at(1))
        self.assertEqual(pending.status, OrderStatus.SUBMISSION_UNKNOWN)
        accepted = self.provider.resolve_submission(order.order_id, at(2), accepted=True)
        self.assertTrue(accepted.cancel_requested)
        done = self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=0)
        self.assertEqual(done.status, OrderStatus.CANCELLED)
        self.assertEqual(len(self.provider.orders()), 1)

    def test_definitive_submission_rejection_clears_a_pending_cancel(self) -> None:
        order = self.entry(unknown=True)
        self.provider.cancel(order.order_id, at(1))
        done = self.provider.resolve_submission(order.order_id, at(2), accepted=False, reason='Rejected')
        self.assertEqual(done.status, OrderStatus.REJECTED)
        self.assertFalse(done.cancel_requested)
        self.assertEqual(self.another_entry().status, OrderStatus.OPEN)

    def test_full_fill_wins_cancel_race_and_cannot_regress_to_cancelled(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        filled = self.provider.fill(order.order_id, 199, at(2))
        self.assertEqual(filled.status, OrderStatus.FILLED)
        self.assertFalse(filled.cancel_requested)
        self.assertEqual(self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=130), filled)
        self.assertEqual(self.provider.reject_cancel(order.order_id, at(4), reason='Already filled'), filled)
        self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 130)

    def test_partial_fill_before_cancel_confirmation_keeps_actual_exposure(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        partial = self.provider.fill(order.order_id, 199, at(2), quantity=65)
        self.assertTrue(partial.cancel_requested)
        cancelled = self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=65)
        self.assertEqual((cancelled.filled_quantity, cancelled.released_quantity), (65, 65))
        self.assertEqual(cancelled.status, OrderStatus.CANCELLED)
        self.assertEqual(self.provider.account(at(3)).positions[0].quantity, 65)
        self.assertEqual(self.provider.account(at(3)).funds.reserved, 0)
        self.assertEqual(self.another_entry().status, OrderStatus.REJECTED)

    def test_cancel_confirmation_waits_for_missing_fills_before_releasing(self) -> None:
        order = self.entry(unknown=True)
        self.provider.cancel(order.order_id, at(1))
        waiting = self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=65)
        self.assertTrue(waiting.working)
        self.assertTrue(waiting.cancel_requested)
        self.assertEqual(waiting.cancel_confirmed_filled_quantity, 65)
        self.assertEqual(self.provider.account(at(3)).positions, ())
        self.assertEqual(self.provider.account(at(3)).funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(self.provider.submit(request(intent_id='blocked', created_at=at(4))).status,
                         OrderStatus.REJECTED)
        final = self.provider.apply_execution(self.event(order, seconds=2), observed_at=at(5))
        self.assertEqual(final.status, OrderStatus.CANCELLED)
        self.assertFalse(final.cancel_requested)
        self.assertEqual((final.filled_quantity, final.released_quantity), (65, 65))
        self.assertEqual(self.provider.account(at(5)).funds.reserved, 0)
        self.assertEqual(self.provider.account(at(5)).positions[0].quantity, 65)
        self.assertFalse(self.provider.reconciliation_required)

    def test_all_fills_in_flight_keep_slot_until_final_quantity_is_posted(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=130)
        first = self.provider.apply_execution(self.event(order, seconds=2), observed_at=at(4))
        self.assertEqual(first.status, OrderStatus.PARTIALLY_FILLED)
        self.assertTrue(first.cancel_requested)
        second = self.provider.apply_execution(self.event(order, seconds=2.5, fill_id='trade-2'), observed_at=at(5))
        self.assertEqual(second.status, OrderStatus.FILLED)
        self.assertFalse(second.cancel_requested)
        self.assertEqual(self.provider.account(at(5)).positions[0].quantity, 130)

    def test_cancel_rejection_keeps_order_and_allows_an_explicit_later_cancel_request(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        rejected = self.provider.reject_cancel(order.order_id, at(2), reason='Cancellation rejected')
        self.assertEqual(rejected.status, OrderStatus.OPEN)
        self.assertFalse(rejected.cancel_requested)
        self.assertEqual(self.provider.account(at(2)).funds.reserved, ENTRY_CASH_HOLD)
        self.assertEqual(self.provider.reject_cancel(order.order_id, at(2.5), reason='Cancellation rejected'), rejected)
        pending = self.provider.cancel(order.order_id, at(3))
        self.assertTrue(pending.cancel_requested)
        self.provider.confirm_cancel(order.order_id, at(4), filled_quantity=0)
        self.assertFalse(self.provider.reconciliation_required)

    def test_unknown_exit_and_pending_cancel_do_not_allow_an_overlapping_sell(self) -> None:
        entry = self.entry()
        self.provider.fill(entry.order_id, 199, at(1))
        sell = self.provider.submit(request(intent_id='exit', side=Side.SELL, created_at=at(2)), outcome_unknown=True)
        self.provider.cancel(sell.order_id, at(3))
        blocked = self.provider.submit(request(intent_id='overlap', side=Side.SELL, created_at=at(4)))
        self.assertEqual(blocked.status, OrderStatus.REJECTED)
        self.provider.resolve_submission(sell.order_id, at(5), accepted=True)
        self.provider.confirm_cancel(sell.order_id, at(6), filled_quantity=0)
        replacement = self.provider.submit(request(intent_id='replacement', side=Side.SELL, created_at=at(7)))
        self.assertEqual(replacement.status, OrderStatus.OPEN)

    def test_cancelled_exit_waits_for_fill_before_replacement_can_use_remaining_quantity(self) -> None:
        entry = self.entry()
        self.provider.fill(entry.order_id, 199, at(1))
        sell = self.provider.submit(request(intent_id='exit', side=Side.SELL, created_at=at(2)))
        self.provider.cancel(sell.order_id, at(3))
        self.provider.confirm_cancel(sell.order_id, at(5), filled_quantity=65)
        self.assertEqual(self.provider.submit(request(intent_id='blocked', side=Side.SELL, quantity=65,
                                                    created_at=at(6))).status, OrderStatus.REJECTED)
        self.provider.apply_execution(self.event(sell, seconds=4, price=200), observed_at=at(7))
        remaining = self.provider.submit(request(intent_id='remaining', side=Side.SELL, quantity=65,
                                                created_at=at(8)))
        self.assertEqual(remaining.status, OrderStatus.OPEN)

    def test_contradictory_cancel_quantity_latches_reconciliation_without_rewriting_fills(self) -> None:
        order = self.entry()
        self.provider.fill(order.order_id, 199, at(1), quantity=65)
        self.provider.cancel(order.order_id, at(2))
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=0)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.provider.reconciliation_required)

    def test_changed_final_quantity_or_rejection_cannot_replace_confirmed_cancel(self) -> None:
        order = self.entry()
        self.provider.cancel(order.order_id, at(1))
        self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=65)
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.confirm_cancel(order.order_id, at(4), filled_quantity=0)
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.reject_cancel(order.order_id, at(4), reason='Conflicting rejection')
        self.assertEqual(self.snapshot(), before)

    def test_unknown_stop_acceptance_restores_trigger_pending_state(self) -> None:
        entry = self.entry()
        self.provider.fill(entry.order_id, 199, at(1))
        stop = self.provider.submit(request(intent_id='stop', side=Side.SELL, kind=OrderKind.STOP_LIMIT,
                                            limit_price=187, trigger_price=188, created_at=at(2)), outcome_unknown=True)
        confirmed = self.provider.resolve_submission(stop.order_id, at(3), accepted=True)
        self.assertEqual(confirmed.status, OrderStatus.TRIGGER_PENDING)

    def test_new_observation_fields_reject_inconsistent_workflow_states(self) -> None:
        order = self.entry()
        changes = [dict(cancel_requested=1), dict(cancel_confirmed_filled_quantity=True),
                   dict(cancel_requested=True, cancel_confirmed_filled_quantity=0),
                   dict(cancel_confirmed_filled_quantity=65)]
        for values in changes:
            with self.subTest(values=values), self.assertRaises(ValueError):
                replace(order, **values)
        with self.assertRaises(ValueError):
            self.provider.confirm_cancel(order.order_id, at(1), filled_quantity=0)

    def test_definitive_unknown_exit_rejection_releases_sell_reservation_only(self) -> None:
        entry = self.entry()
        self.provider.fill(entry.order_id, 199, at(1))
        sell = self.provider.submit(request(intent_id='exit', side=Side.SELL, created_at=at(2)), outcome_unknown=True)
        self.provider.resolve_submission(sell.order_id, at(3), accepted=False, reason='Definitive rejection')
        self.assertEqual(self.provider.account(at(3)).positions[0].quantity, 130)
        replacement = self.provider.submit(request(intent_id='replacement', side=Side.SELL, created_at=at(4)))
        self.assertEqual(replacement.status, OrderStatus.OPEN)

    def test_submission_and_cancel_rejection_require_explicit_outcome_arguments(self) -> None:
        order = self.entry(unknown=True)
        with self.assertRaises(ValueError):
            self.provider.resolve_submission(order.order_id, at(1), accepted=False)
        with self.assertRaises(ValueError):
            self.provider.resolve_submission(order.order_id, at(1), accepted=1)
        self.assertEqual(self.provider.get_order(order.order_id), order)

    def test_terminal_rejected_order_cannot_gain_executions_from_cancel_confirmation(self) -> None:
        order = self.entry(unknown=True)
        rejected = self.provider.resolve_submission(order.order_id, at(1), accepted=False, reason='Rejected')
        with self.assertRaises(ExecutionReconciliationRequired):
            self.provider.confirm_cancel(order.order_id, at(2), filled_quantity=65)
        self.assertEqual(self.provider.get_order(order.order_id), rejected)
        self.assertTrue(self.provider.reconciliation_required)

    def test_uncertain_submit_and_cancel_race_work_without_network(self) -> None:
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')), \
             patch('requests.sessions.Session.request', side_effect=AssertionError('HTTP forbidden')), \
             patch.dict('sys.modules', {'SmartApi': None, 'myQuant.live.broker_adapter': None}):
            order = self.entry(unknown=True)
            self.provider.cancel(order.order_id, at(1))
            self.provider.confirm_cancel(order.order_id, at(3), filled_quantity=65)
            final = self.provider.apply_execution(self.event(order, seconds=2), observed_at=at(4))
            self.assertEqual(final.status, OrderStatus.CANCELLED)
            self.assertEqual(self.provider.account(at(4)).positions[0].quantity, 65)


if __name__ == '__main__':
    unittest.main()
