"""Provider -> existing PositionManager execution facts; finance is deferred."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager, PositionStatus
from myQuant.live.execution_contract import Fill, OrderStatus, Side
from myQuant.live.execution_updates import ExecutionReconciliationRequired
from myQuant.live.paper_executor import PaperExecutor
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tests.test_execution_contract import AT, request
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


def at(seconds):
    return AT + timedelta(seconds=seconds)


class ConfirmedPositionTests(unittest.TestCase):
    def setUp(self) -> None:
        configure_market_timezone('Asia/Kolkata')
        self.config = validate_and_freeze_config(create_config_from_defaults(RunProfile.FILE_PAPER))
        self.provider = PaperExecutor(self.config)
        self.callback = Mock()
        self.manager = PositionManager(self.config, DummyCapital(self.config), strategy_callback=self.callback)
        self.manager.calculate_total_costs = Mock(side_effect=AssertionError('Charges belong to the next step'))
        self.manager._save_checkpoint = Mock()
        self.entry = self.provider.submit(request())

    def bind(self, order=None, pid='p1', decision='decision-1'):
        self.manager.bind_execution_order(self.entry if order is None else order,
                                          position_id=pid, entry_decision_id=decision)

    def fill(self, order, price, seconds, quantity=None):
        updated = self.provider.fill(order.order_id, price, at(seconds), quantity=quantity)
        event = self.provider.fills()[-1]
        self.assertTrue(self.manager.apply_confirmed_execution(updated, event))
        return updated, event

    def bought(self):
        self.bind()
        return self.fill(self.entry, 199, 1)

    def sell(self, *, quantity=130, limit=202, seconds=2, intent='exit', reason='TP2'):
        order = self.provider.submit(request(intent_id=intent, side=Side.SELL, quantity=quantity,
                                              limit_price=limit, created_at=at(seconds), reason=reason))
        self.bind(order)
        return order

    def snapshot(self):
        return (tuple((pid, p.current_quantity, p.initial_quantity, p.confirmed_average_price,
                       p.confirmed_realized_gross_pnl, p.status) for pid, p in self.manager.positions.items()),
                self.manager.confirmed_executions, self.manager.confirmed_realized_gross_pnl)

    def test_acknowledgement_binds_identity_without_creating_exposure(self) -> None:
        self.bind()
        self.assertEqual(self.manager.positions, {})
        self.assertEqual(self.manager.entries_opened_on(AT), 0)
        self.assertEqual(self.manager.confirmed_executions, ())
        self.assertFalse(self.manager.confirmed_accounting_pending)

    def test_complete_offline_entry_exit_cycle_uses_confirmed_facts(self) -> None:
        self.bought()
        position = self.manager.positions['p1']
        self.assertEqual((position.initial_quantity, position.current_quantity), (130, 130))
        self.assertEqual(position.confirmed_average_price, 199)
        self.assertEqual(position.entry_decision_id, 'decision-1')
        self.assertEqual(position.entry_time, at(1))
        self.fill(self.sell(), 202, 3)
        self.assertFalse(self.manager.positions)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, 390)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl,
                         self.provider.account(at(3)).funds.realized_gross_pnl)
        self.assertEqual(self.manager.entries_opened_on(at(3)), 1)

    def test_partial_entry_updates_actual_quantity_and_average_as_price_moves(self) -> None:
        self.bind()
        self.fill(self.entry, 199, 1, quantity=65)
        self.assertEqual(self.manager.positions['p1'].current_quantity, 65)
        self.fill(self.entry, 200, 2)
        position = self.manager.positions['p1']
        self.assertEqual(position.current_quantity, 130)
        self.assertEqual(position.initial_quantity, 130)
        self.assertEqual(position.confirmed_average_price, Decimal('199.5'))
        self.assertEqual(position.entry_time, at(1))
        self.assertEqual(self.manager.entries_opened_on(at(2)), 1)

    def test_weighted_average_is_not_subject_to_order_price_tick_validation(self) -> None:
        self.bind()
        self.fill(self.entry, '199.95', 1, quantity=65)
        self.fill(self.entry, 200, 2)
        self.assertEqual(self.manager.positions['p1'].confirmed_average_price, Decimal('199.975'))
        self.fill(self.sell(quantity=65, limit='200.05', seconds=3), '200.05', 4)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, Decimal('4.875'))

    def test_adverse_exit_execution_is_recorded_without_waiting_for_entry_or_target_price(self) -> None:
        self.bought()
        self.fill(self.sell(limit=187, reason='Metric Exit'), 187, 3)
        self.assertFalse(self.manager.positions)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, -1560)

    def test_tp2_does_not_become_final_until_the_remaining_quantity_executes(self) -> None:
        self.bought()
        sell = self.sell()
        self.fill(sell, 202, 3, quantity=65)
        position = self.manager.positions['p1']
        self.assertEqual(position.current_quantity, 65)
        self.assertEqual(position.status, PositionStatus.PARTIALLY_CLOSED)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, 195)
        self.fill(sell, 203, 4)
        self.assertFalse(self.manager.positions)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, 455)

    def test_partial_entry_cancellation_does_not_erase_executed_exposure(self) -> None:
        self.bind()
        _, event = self.fill(self.entry, 199, 1, quantity=65)
        self.provider.cancel(self.entry.order_id, at(2))
        cancelled = self.provider.confirm_cancel(self.entry.order_id, at(2), filled_quantity=65)
        self.assertFalse(self.manager.apply_confirmed_execution(cancelled, event))
        self.assertEqual(self.manager.positions['p1'].current_quantity, 65)
        self.fill(self.sell(quantity=65, limit=198, seconds=3), 198, 4)
        self.assertEqual(self.manager.confirmed_realized_gross_pnl, -65)

    def test_duplicate_execution_is_a_noop_with_new_or_older_order_snapshot(self) -> None:
        self.bind()
        old, event = self.fill(self.entry, 199, 1, quantity=65)
        latest, _ = self.fill(self.entry, 200, 2)
        before = self.snapshot()
        self.assertFalse(self.manager.apply_confirmed_execution(latest, event))
        self.assertFalse(self.manager.apply_confirmed_execution(old, event))
        self.assertEqual(self.snapshot(), before)

    def test_changed_execution_identity_is_rejected_without_mutation(self) -> None:
        order, event = self.bought()
        before = self.snapshot()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.manager.apply_confirmed_execution(order, replace(event, price=198))
        self.assertEqual(self.snapshot(), before)

    def test_unknown_submission_cannot_create_a_holding_from_a_request(self) -> None:
        self.provider.cancel(self.entry.order_id, AT)
        self.provider.confirm_cancel(self.entry.order_id, AT, filled_quantity=0)
        order = self.provider.submit(request(intent_id='unknown', created_at=at(1)), outcome_unknown=True)
        self.bind(order)
        event = Fill('unconfirmed', order.order_id, 'PAPER', order.request.contract, Side.BUY, 65, 199, at(1))
        with self.assertRaises(ExecutionReconciliationRequired):
            self.manager.apply_confirmed_execution(order, event)
        self.assertFalse(self.manager.positions)
        updated = self.provider.apply_execution(event, observed_at=at(2))
        self.assertTrue(self.manager.apply_confirmed_execution(updated, event))
        self.assertEqual(self.manager.positions['p1'].current_quantity, 65)

    def test_conflicting_order_binding_cannot_redirect_execution(self) -> None:
        self.bind()
        with self.assertRaises(ExecutionReconciliationRequired):
            self.bind(pid='another-position')
        updated, event = self.fill(self.entry, 199, 1)
        self.assertIn('p1', self.manager.positions)
        self.assertNotIn('another-position', self.manager.positions)

    def test_mismatched_identity_and_unconfirmed_quantity_are_rejected_atomically(self) -> None:
        self.bind()
        order = self.provider.fill(self.entry.order_id, 199, at(1), quantity=65)
        original = self.provider.fills()[-1]
        before = self.snapshot()
        for changes in ({'account_id': 'OTHER'}, {'order_id': 'unknown'}, {'side': Side.SELL}, {'quantity': 130}):
            with self.subTest(changes=changes), self.assertRaises(ExecutionReconciliationRequired):
                self.manager.apply_confirmed_execution(order, replace(original, **changes))
            self.assertEqual(self.snapshot(), before)

    def test_exit_binding_requires_the_correct_original_position(self) -> None:
        self.bought()
        order = self.provider.submit(request(intent_id='exit', side=Side.SELL, created_at=at(2)))
        with self.assertRaises(ExecutionReconciliationRequired):
            self.bind(order, pid='wrong-position')
        self.bind(order)
        self.fill(order, 200, 3)
        self.assertFalse(self.manager.positions)

    def test_late_remaining_entry_can_reopen_only_its_original_lifecycle(self) -> None:
        self.bind()
        self.fill(self.entry, 199, 1, quantity=65)
        self.fill(self.sell(quantity=65), 202, 3)
        self.assertFalse(self.manager.positions)
        self.fill(self.entry, 200, 4)
        position = self.manager.positions['p1']
        self.assertEqual(position.current_quantity, 65)
        self.assertEqual(position.initial_quantity, 130)
        self.assertEqual(position.entry_decision_id, 'decision-1')
        self.assertEqual(position.confirmed_realized_gross_pnl, 195)
        self.assertEqual(self.manager.entries_opened_on(at(4)), 1)

    def test_late_execution_requiring_cost_basis_rewind_is_not_silently_posted(self) -> None:
        self.bind()
        original, _ = self.fill(self.entry, 199, 1, quantity=65)
        self.fill(self.sell(quantity=65), 202, 3)
        final_order = replace(original, status=OrderStatus.FILLED, filled_quantity=130,
                              remaining_quantity=0, average_price=199, observed_at=at(4))
        late = Fill('late-buy', self.entry.order_id, 'PAPER', self.entry.request.contract,
                    Side.BUY, 65, 199, at(2))
        before = self.snapshot()
        with self.assertRaisesRegex(ExecutionReconciliationRequired, 'cost basis'):
            self.manager.apply_confirmed_execution(final_order, late)
        self.assertEqual(self.snapshot(), before)

    def test_legacy_entry_and_close_cannot_bypass_the_confirmed_path(self) -> None:
        self.bought()
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            self.manager.open_position('NIFTY', 200, at(2), at(2))
        with self.assertRaises(RuntimeError):
            self.manager.close_position_full('p1', 198, at(2), 'Exit', at(2))
        with self.assertRaises(RuntimeError):
            self.manager.check_exit_conditions('p1', 187, at(2), at(2))
        self.assertEqual(self.snapshot(), before)

    def test_cash_charges_net_trade_rows_callbacks_and_checkpoints_are_not_posted_here(self) -> None:
        self.bought()
        self.fill(self.sell(), 202, 3)
        self.assertEqual(self.manager.reserved_capital, 0)
        self.assertEqual(self.manager.daily_pnl, 0)
        self.assertEqual(self.manager.completed_trades, [])
        self.assertTrue(self.manager.confirmed_accounting_pending)
        self.manager.calculate_total_costs.assert_not_called()
        self.manager._save_checkpoint.assert_not_called()
        self.callback.assert_not_called()

    def test_pending_financials_are_not_reported_as_zero_or_gross_net_pnl(self) -> None:
        self.bought()
        row = self.manager.get_open_positions()[0]
        self.assertEqual(row['quantity'], 130)
        self.assertTrue(row['accounting_pending'])
        self.assertIsNone(row['net_pnl'])
        for call in (self.manager.get_trade_history, self.manager.get_performance_summary,
                     lambda: self.manager.daily_realized_pnl(at(2)), lambda: self.manager.get_portfolio_value(200)):
            with self.subTest(call=call), self.assertRaisesRegex(RuntimeError, 'settlement is pending'):
                call()
        status = self.manager.refresh_daily_risk(at(2))
        self.assertTrue(status['paused'])
        self.assertFalse(status['initialized'])

    def test_net_pnl_and_reset_cannot_discard_pending_execution_accounting(self) -> None:
        self.bought()
        with self.assertRaises(RuntimeError):
            self.manager.positions['p1'].get_total_pnl(200)
        with self.assertRaises(RuntimeError):
            self.manager.reset()
        self.assertTrue(self.manager.positions)

    def test_legacy_history_cannot_be_mixed_into_the_new_execution_owner(self) -> None:
        manager = PositionManager(self.config, DummyCapital(self.config))
        pid = manager.open_position('NIFTY', 200, AT, AT)
        with self.assertRaises(ValueError):
            manager.bind_execution_order(self.entry, position_id='p1', entry_decision_id='decision-1')
        self.assertIn(pid, manager.positions)

    def test_provider_and_position_projection_cycle_remains_offline(self) -> None:
        with patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')), \
             patch('requests.sessions.Session.request', side_effect=AssertionError('HTTP forbidden')), \
             patch.dict('sys.modules', {'SmartApi': None, 'myQuant.live.broker_adapter': None}):
            self.bought()
            self.fill(self.sell(limit=198), 198, 3)
            self.assertFalse(self.manager.positions)


if __name__ == '__main__':
    unittest.main()
