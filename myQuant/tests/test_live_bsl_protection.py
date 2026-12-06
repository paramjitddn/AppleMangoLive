"""Test Step 7 using the journal, mock SmartAPI calls, and real fill reconciliation."""
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from myQuant.live.angel_buy_cancellation import AngelBuyCancellation
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.bsl_protection import BSL_EXIT, BslPolicy, BslState, advance_bsl
from myQuant.live.execution_contract import Side
from myQuant.live.execution_journal import JournalError
from myQuant.tests.test_execution_contract import request
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture


class LiveBslFixture(LiveSellFixture):
    def setUp(self):
        super().setUp()
        self.risk = self.trader.config['risk']

    def step(self, premium, **changes):
        options = dict(contract=self.contract, at=self.at, intent_id='bsl-1', observed_price=premium,
                       effective_bsl_points=12, adaptive_bsl=False, stop_limit_price='187')
        options.update(changes)
        return advance_bsl(self.trader, self.adapter, **options)

    def accept(self, order_id):
        self.sdk.return_value = {'status': True, 'data': {'orderid': order_id}}

    def stop_row(self, *, order_id='stop-parent', status='trigger pending', quantity=65, trigger='188',
                 limit='187', filled=0):
        tag = self.journal.state['orders']['bsl-1']['request']['tag']
        row = self.sell_row(tag, order_id, self.at, status=status, quantity=quantity, filled=filled)
        return dict(row, ordertype='STOPLOSS_LIMIT', variety='STOPLOSS', price=limit, triggerprice=trigger)


class LiveBslProtectionTests(LiveBslFixture, unittest.TestCase):
    def test_partial_buy_cancellation_then_stop_child_gap_and_confirmed_flat(self):
        self.place_entry(filled=65, status='open')
        cancel = Mock(return_value={'status': True, 'data': {'orderid': 'entry-order'}})
        cancellation = AngelBuyCancellation(SimpleNamespace(cancelOrder=cancel), account_id='CLIENT')
        self.assertIs(self.step('197', cancellation=cancellation).state, BslState.UNPROTECTED)
        cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.sdk.assert_not_called()
        buy = dict(self.entry_order, status='cancelled')
        self.publish(net=65, orders=(buy,), trades=self.entry_trades)
        self.accept('stop-parent')
        sent = self.step('197')
        self.assertIs(sent.state, BslState.PENDING)
        self.assertIs(sent.placement.outcome, PlacementOutcome.ACKNOWLEDGED)
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['variety'], payload['ordertype'], payload['transactiontype'],
                          payload['quantity'], payload['triggerprice'], payload['price']),
                         ('STOPLOSS', 'STOPLOSS_LIMIT', 'SELL', '65', '188.00', '187'))
        stop_at = self.at
        armed = self.stop_row()
        self.publish(net=65, orders=(buy, armed), trades=self.entry_trades)
        self.assertIs(self.step('196').state, BslState.ARMED)

        parent = dict(armed, status='complete')
        self.publish(net=65, orders=(buy, parent), trades=self.entry_trades)
        self.assertTrue(self.service._pending)
        self.assertEqual(self.journal.state['orders']['bsl-1']['phase'], 'ACKNOWLEDGED')
        self.assertIs(self.step('185').state, BslState.UNVERIFIED)
        self.assertIsNone(self.journal.state['flatten'])
        self.assertTrue(self.trader.is_running)
        child = self.sell_row(None, 'stop-child', stop_at, quantity=65)
        child = dict(child, parentorderid='unrelated', price='187')
        self.publish(net=65, orders=(buy, parent, child), trades=self.entry_trades)
        self.assertNotIn('triggered_order_id', self.journal.state['orders']['bsl-1'])
        child['parentorderid'] = 'stop-parent'
        self.publish(net=65, orders=(buy, parent, child), trades=self.entry_trades)
        self.assertEqual(self.journal.state['orders']['bsl-1']['triggered_order_id'], 'stop-child')
        self.assertIs(self.step('185').state, BslState.TRIGGERED)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        with self.assertRaisesRegex(JournalError, 'Journal order outcome unresolved'):
            self.sell(65, 'competing-sell')
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.assertIs(self.step('185').state, BslState.TRIGGERED)
        self.sdk.assert_called_once()

        child = dict(child, status='complete', filledshares='65')
        self.publish(net=0, orders=(buy, parent, child), trades=self.entry_trades)
        self.assertTrue(self.trader.is_running)
        trades = (*self.entry_trades, self.fill('stop-child', 'stop-fill', 'SELL', 65, self.at))
        for _ in range(2):
            self.publish(net=0, orders=(buy, parent, child), trades=trades)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.journal.state['orders']['bsl-1']['phase'], 'TERMINAL')
        self.assertEqual([fill.fill_id for fill in self.trader.position_manager.confirmed_executions],
                         ['buy-fill', 'stop-fill'])
        self.assertIs(self.step('186').state, BslState.FLAT)

    def test_delayed_fixed_threshold_and_acknowledgement_timeout_recover_exact_stop(self):
        self.risk['bsl_arming_mode'] = 'DELAYED'
        self.place_entry()
        self.assertIs(self.step('194.05').state, BslState.UNARMED)
        self.sdk.assert_not_called()
        self.sdk.side_effect = TimeoutError
        result = self.step('194')
        self.assertIs(result.placement.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.assertTrue(self.service._pending)
        self.journal.close()
        self.journal = self.open_journal()
        stop = self.stop_row(quantity=130)
        for changes in ({'triggerprice': '187'}, {'ordertag': None}):
            self.publish(net=130, orders=(self.entry_order, stop | changes), trades=self.entry_trades)
            self.assertIs(self.step('193').state, BslState.UNVERIFIED)
            self.assertIsNone(self.journal.state['orders']['bsl-1']['order_id'])
        self.publish(net=130, orders=(self.entry_order, stop), trades=self.entry_trades)
        self.assertIs(self.step('193').state, BslState.ARMED)
        self.sdk.assert_called_once()

    def test_stop_on_original_id_settles_only_after_confirmed_fill(self):
        self.place_entry()
        self.accept('stop-parent')
        self.step('197')
        stop_at = self.at
        armed = self.stop_row(quantity=130)
        self.publish(net=130, orders=(self.entry_order, armed), trades=self.entry_trades)
        self.assertIs(self.step('196').state, BslState.ARMED)
        self.publish(net=130, orders=(self.entry_order, dict(armed, status='open')), trades=self.entry_trades)
        self.assertIs(self.step('187').state, BslState.TRIGGERED)
        complete = dict(armed, status='complete', filledshares='130')
        self.publish(net=0, orders=(self.entry_order, complete), trades=self.entry_trades)
        self.assertTrue(self.trader.is_running)
        fills = (*self.entry_trades, self.fill('stop-parent', 'stop-fill', 'SELL', 130, stop_at))
        self.publish(net=0, orders=(self.entry_order, complete), trades=fills)
        self.assertFalse(self.trader.is_running)
        self.assertEqual(self.journal.state['orders']['bsl-1']['phase'], 'TERMINAL')

    def test_adaptive_bsl_arms_immediately_even_with_delayed_fixed_policy(self):
        self.risk['bsl_arming_mode'] = 'DELAYED'
        self.place_entry()
        self.accept('stop-parent')
        result = self.step('199', adaptive_bsl=True, effective_bsl_points=8, stop_limit_price='191')
        self.assertEqual(result.trigger, Decimal('192'))
        self.assertIs(result.placement.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_args.args[0]['triggerprice'], '192.00')

    def test_gap_before_arming_uses_persistent_reduce_only_limit(self):
        self.risk['bsl_arming_mode'] = 'DELAYED'
        self.place_entry()
        self.assertIs(self.step('196').state, BslState.UNARMED)
        self.assertIs(self.step('184').state, BslState.EXIT_DUE)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.sdk.assert_not_called()
        self.accept('exit-gap')
        result = self.step('189', exit_limit_price='188.95')
        self.assertIs(result.placement.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_args.args[0]['ordertype'], 'LIMIT')
        self.assertNotIn('triggerprice', self.sdk.call_args.args[0])
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '130')

    def test_tp1_touch_and_partial_fill_preserve_initial_policy_then_arm_only_ratchet(self):
        self.risk['bsl_arming_mode'] = 'DELAYED'
        self.place_entry(filled=260, quantity=260)
        self.assertIs(self.step('202', tp1_quantity=130).state, BslState.UNARMED)
        self.accept('tp1')
        sent = self.at
        take_profit = request(account_id='CLIENT', side=Side.SELL, intent_id='tp1', created_at=sent,
                              quantity=130, reason='Take Profit 1')
        self.journal.submit_live_exit(self.adapter, take_profit, at=sent,
                                      account_view=self.trader.broker_account_view,
                                      request_refresh=self.queue_refresh)
        row = self.sell_row('tp1', 'tp1', sent, filled=65)
        trades = (*self.entry_trades, self.fill('tp1', 'tp1-fill-1', 'SELL', 65, sent))
        self.publish(net=195, orders=(self.entry_order, row), trades=trades)
        partial = self.step('202', tp1_quantity=130)
        self.assertIs(partial.state, BslState.PENDING)
        self.assertEqual(partial.trigger, Decimal('188'))
        self.sdk.assert_called_once()

        fills = (*trades, self.fill('tp1', 'tp1-fill-2', 'SELL', 65, self.at))
        self.publish(net=130, orders=(self.entry_order, dict(row, status='complete', filledshares='130')),
                     trades=fills)
        self.accept('ratchet')
        complete = self.step('202', tp1_quantity=130, stop_limit_price='199')
        self.assertIs(complete.placement.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_args.args[0]['triggerprice'], '200.00')
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '130')

    def test_stop_price_validation_and_rejection_leave_exposure_unprotected(self):
        self.place_entry()
        for limit in ('188.05', '187.01', '150'):
            with self.subTest(limit=limit):
                result = self.step('200', stop_limit_price=limit)
                self.assertIs(result.placement.outcome, PlacementOutcome.NOT_SENT)
                self.assertIs(result.state, BslState.UNPROTECTED)
        self.sdk.assert_not_called()
        self.assertNotIn('bsl-1', self.journal.state['orders'])
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        result = self.step('200')
        self.assertIs(result.placement.outcome, PlacementOutcome.REJECTED)
        self.assertIs(result.state, BslState.UNPROTECTED)
        self.assertIs(self.step('200').state, BslState.UNPROTECTED)
        self.sdk.assert_called_once()

    def test_arming_distance_validation_and_same_level_fallback(self):
        policy = BslPolicy.from_risk({'bsl_arming_mode': 'DELAYED', 'bsl_arming_distance_points': 6})
        self.assertIsNone(policy.arming_level(
            Decimal('200'), Decimal('194'), adaptive=False, tp1_complete=False, tick=Decimal('0.05')))
        self.assertEqual(policy.arming_level(
            Decimal('200'), Decimal('188'), adaptive=False, tp1_complete=False, tick=Decimal('0.05')),
            Decimal('194'))
        for mode, distance in (('WRONG', 6), ('DELAYED', True), ('DELAYED', 0), ('DELAYED', 'nan')):
            with self.subTest(mode=mode, distance=distance), self.assertRaises(ValueError):
                BslPolicy.from_risk({'bsl_arming_mode': mode, 'bsl_arming_distance_points': distance})
