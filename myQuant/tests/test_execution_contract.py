from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal
import unittest

from myQuant.live.angel_policy import validate_order
from myQuant.live.execution_contract import (
    AccountObservation, Fill, FundsObservation, OptionContract, OrderKind,
    OrderObservation, OrderRequest, OrderStatus, PositionObservation, Side,
)
from myQuant.utils.contract_snapshot import ContractSnapshot, CONTRACT_SNAPSHOT_SCHEMA


AT = datetime(2026, 11, 4, 5, 0, tzinfo=timezone.utc)
ENTRY_CASH_HOLD = Decimal('26035.311284')  # 130 at 200 plus the configured buy charges.


def contract(**changes):
    values = dict(symbol='NIFTY10NOV2624000CE', token='12345', expiry=date(2026, 11, 10),
                  lot_size=65, tick_size=Decimal('.05'), freeze_quantity=1300)
    return OptionContract(**(values | changes))


def request(**changes):
    values = dict(intent_id='entry-1', account_id='PAPER', contract=contract(), side=Side.BUY,
                  quantity=130, kind=OrderKind.LIMIT, created_at=AT, limit_price=Decimal('200'))
    return OrderRequest(**(values | changes))


class ExecutionContractTests(unittest.TestCase):
    def test_contract_reuses_normalized_snapshot_without_guessing_freeze_quantity(self):
        snapshot = ContractSnapshot(CONTRACT_SNAPSHOT_SCHEMA, 'NIFTY10NOV2624000CE', '12345',
                                    'NFO', 65, .05, 'OPTIDX', '10NOV2026', AT, 'a' * 64)
        selected = OptionContract.from_snapshot(snapshot, freeze_quantity=1300)
        self.assertEqual(selected, contract())
        self.assertEqual(selected.tick_size, Decimal('.05'))
        with self.assertRaises(TypeError):
            OptionContract.from_snapshot(snapshot)
        with self.assertRaises(ValueError):
            OptionContract.from_snapshot(replace(snapshot, expiry=None), freeze_quantity=1300)

    def test_request_and_nested_contract_are_immutable(self):
        order = request(limit_price='200.05')
        self.assertEqual(order.limit_price, Decimal('200.05'))
        with self.assertRaises(FrozenInstanceError):
            order.quantity = 1
        with self.assertRaises(FrozenInstanceError):
            order.contract.lot_size = 1

    def test_bad_numeric_and_time_values_are_rejected(self):
        for changes in [dict(quantity=True), dict(quantity=65.5), dict(quantity=-65),
                        dict(created_at=AT.replace(tzinfo=None)), dict(limit_price='NaN'),
                        dict(limit_price='Infinity'), dict(limit_price=0), dict(side='BUY')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                request(**changes)
        for changes in [dict(lot_size=True), dict(tick_size=0), dict(freeze_quantity=64), dict(expiry='2026-11-10')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                contract(**changes)

    def test_order_observations_reconcile_and_do_not_invent_fill_prices(self):
        order = request()
        observation = OrderObservation('o1', order, OrderStatus.OPEN, 0, 130, 0, None, AT)
        self.assertTrue(observation.working)
        for changes in [dict(filled_quantity=65), dict(average_price=200),
                        dict(status=OrderStatus.FILLED), dict(observed_at=AT.replace(day=3))]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(observation, **changes)
        partial = replace(observation, status=OrderStatus.PARTIALLY_FILLED,
                          filled_quantity=65, remaining_quantity=65, average_price=200)
        self.assertTrue(partial.working)

    def test_cancelled_and_rejected_observations_release_unfilled_quantity(self):
        order = request()
        for status, reason in [(OrderStatus.CANCELLED, ''), (OrderStatus.REJECTED, 'margin')]:
            observation = OrderObservation('o1', order, status, 0, 0, 130, None, AT, reason)
            self.assertFalse(observation.working)

    def test_funds_zero_is_valid_and_signed_pnl_is_supported(self):
        funds = FundsObservation(0, 0, -20)
        account = AccountObservation('PAPER', AT, (), funds)
        self.assertEqual(account.funds.available, 0)
        self.assertEqual(FundsObservation(10, 11, 0).available, 0)
        self.assertEqual(FundsObservation(-10, 0, -20).cash, -10)
        with self.assertRaises(ValueError):
            FundsObservation(10, -1, 0)
        with self.assertRaises(ValueError):
            PositionObservation(contract(), -65, 200)
        with self.assertRaises(ValueError):
            Fill('f1', 'o1', 'PAPER', contract(), Side.BUY, 0, 200, AT)


class AngelOrderEligibilityTests(unittest.TestCase):
    def test_freeze_ceiling_need_not_itself_be_a_lot_multiple(self):
        selected = contract(freeze_quantity=100)
        validate_order(request(contract=selected, quantity=65))
        with self.assertRaises(ValueError):
            validate_order(request(contract=selected, quantity=130))

    def test_nifty_call_and_put_limit_orders_are_valid(self):
        for suffix in ('CE', 'PE'):
            validate_order(request(contract=contract(symbol='NIFTY10NOV2624000' + suffix)))

    def test_other_contracts_products_and_unsupported_capabilities_are_blocked(self):
        changes = [dict(contract=contract(underlying='BANKNIFTY')), dict(contract=contract(exchange='BFO')),
                   dict(contract=contract(instrument_type='FUTIDX')), dict(contract=contract(symbol='NIFTYNXT5010NOV26CE')),
                   dict(quantity=66), dict(quantity=1365), dict(product='CARRYFORWARD'), dict(validity='IOC'),
                   dict(limit_price='200.01'), dict(tag='a' * 20), dict(kind=OrderKind.MARKET),
                   dict(kind=OrderKind.STOP_MARKET, trigger_price=188)]
        for values in changes:
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_order(request(**values))

    def test_sell_stop_limit_relationship_and_ticks(self):
        valid = request(side=Side.SELL, kind=OrderKind.STOP_LIMIT, trigger_price=188, limit_price=187.5)
        validate_order(valid)
        for values in [dict(limit_price=188.5), dict(trigger_price=188.01), dict(side=Side.BUY)]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_order(replace(valid, **values))

    def test_cutoffs_block_entries_without_blocking_eligible_later_exits(self):
        at = AT.replace(hour=9, minute=50)  # 15:20 IST
        with self.assertRaises(ValueError):
            validate_order(request(created_at=at))
        validate_order(request(side=Side.SELL, created_at=at))
        for at in [AT.replace(hour=3), AT.replace(day=7), AT.replace(day=11)]:
            with self.subTest(at=at), self.assertRaises(ValueError):
                validate_order(request(created_at=at))

    def test_december_rule_does_not_apply_early_and_expiry_closes_earlier(self):
        for day, expiry, utc_time, allowed in [
            (date(2026, 11, 4), date(2026, 11, 10), (10, 10), False),
            (date(2026, 12, 7), date(2026, 12, 8), (10, 10), True),
            (date(2026, 12, 8), date(2026, 12, 8), (10, 0), False),
        ]:
            at = datetime(day.year, day.month, day.day, *utc_time, tzinfo=timezone.utc)
            order = request(side=Side.SELL, created_at=at, contract=contract(expiry=expiry))
            if allowed:
                validate_order(order)
            else:
                with self.assertRaises(ValueError):
                    validate_order(order)
