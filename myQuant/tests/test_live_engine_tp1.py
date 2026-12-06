"""Exercise the offline engine's TP1 SELL ownership through broker events."""
from datetime import datetime
from decimal import Decimal
import json
import unittest
from unittest.mock import call

from myQuant.live.bsl_protection import BSL_EXIT, BslState
from myQuant.live.execution_contract import direct_tp1_target_intent
from myQuant.live.tp2_handoff import TargetHandoffState as State
from myQuant.tests.test_live_engine_buy_bsl import LiveEngineBuyBslFixture


INITIAL = 'BUY:entry:initial-bsl'
HANDOFF = f'{INITIAL}:tp1'


class LiveEngineTp1Fixture(LiveEngineBuyBslFixture):
    tp1_working_seconds = 6

    @property
    def tp1(self):
        return self.trader._live_entry_protection.tp1_progress

    @property
    def handoff(self):
        return self.journal.state['orders'][INITIAL]['tp1_handoff']

    def arm_initial(self, quantity=130, *, additional_ids=None):
        ids = {
            'BUY:entry': 'entry-order',
            INITIAL: 'stop-parent',
            f'{HANDOFF}/target': 'tp1-target',
            f'{HANDOFF}/restore': 'restored-stop',
        }
        if self.automatic_flatten:
            ids['BUY:entry:flatten'] = 'flatten-order'
        ids.update(additional_ids or {})

        def respond(payload):
            actions = json.loads(self.journal.path.read_text())['orders']
            intent, = (key for key, action in actions.items() if action['request']['tag'] == payload['ordertag'])
            self.assertEqual(actions[intent]['phase'], 'UNKNOWN')
            return {'status': True, 'data': {'orderid': ids[intent]}}

        self.sdk.side_effect = respond
        self.cancel.side_effect = self.accept_cancel
        self.buy(lots=quantity // 65)
        self.entry = self.entry_row(quantity, 'complete', quantity=str(quantity))
        self.buy_fills = (self.fill('entry-order', 'buy-1', 'BUY', quantity, self.at),)
        self.publish(net=quantity, orders=(self.entry,), trades=self.buy_fills)
        self.stop = self.stop_row(quantity)
        self.snapshot(net=quantity)
        self.assertIs(self.protection.state, BslState.ARMED)

    @staticmethod
    def accept_cancel(order_id, variety):
        return {'status': True, 'data': {'orderid': order_id}}

    def snapshot(self, *extra, net=130, fills=()):
        self.publish(net=net, orders=(self.entry, self.stop, *extra), trades=(*self.buy_fills, *fills))

    def cancel_initial(self):
        self.tick(bid=20200)
        self.assertIs(self.tp1, State.STOP_SETTLEMENT)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertNotIn('stop_cancelled_at', self.handoff)
        self.assertEqual(self.sdk.call_count, 2)

    def confirm_cancel_and_send_target(self, net=130, *, target_quantity=65):
        self.stop = dict(self.stop, status='cancelled')
        self.snapshot(net=net)
        self.assertIs(self.tp1, State.TARGET_WORKING)
        self.assertEqual(self.handoff['stop_cancelled_at'], self.at.isoformat())
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], order['price'], order['ordertype'], order['variety']),
                         (str(target_quantity), '202.00', 'LIMIT', 'NORMAL'))
        return self.sell_row(order['ordertag'], 'tp1-target', self.at,
                             quantity=target_quantity) | {'price': '202.00'}

    def restored_row(self, *, quantity, trigger, limit, order_id='restored-stop'):
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], Decimal(order['triggerprice']), Decimal(order['price']),
                          order['variety']), (str(quantity), Decimal(trigger), Decimal(limit), 'STOPLOSS'))
        return self.sell_row(order['ordertag'], order_id, self.at,
                             status='trigger pending', quantity=quantity) | {
            'ordertype': 'STOPLOSS_LIMIT', 'variety': 'STOPLOSS', 'triggerprice': trigger, 'price': limit,
        }


class LiveEngineDirectTp1Tests(LiveEngineTp1Fixture, unittest.TestCase):
    automatic_flatten = True
    bsl_arming_mode = 'DELAYED'
    tp2_working_seconds = 6

    @property
    def direct(self):
        return self.journal.state['orders']['BUY:entry']['direct_tp1']

    def start_position(self):
        self.trader.position_manager.first_trade_lots = 4
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-order'}}
        self.cancel.side_effect = self.accept_cancel
        self.buy(distance=None, lots=4)
        self.entry = self.entry_row(260, 'complete', quantity='260')
        self.buy_fills = (self.fill('entry-order', 'buy', 'BUY', 260, self.at),)
        self.observe(net=260)
        self.assertIs(self.protection.state, BslState.UNARMED)
        self.sdk.assert_called_once()

    def observe(self, *rows, net, fills=()):
        self.publish(net=net, orders=(self.entry, *rows), trades=(*self.buy_fills, *fills))

    def start_target(self, *, timeout=False, exchange_lag_ms=0):
        self.start_position()
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'tp1-first'}}
        if timeout:
            self.sdk.side_effect = TimeoutError
        self.tick(bid=20200, exchange_lag_ms=exchange_lag_ms)
        self.sdk.side_effect = None
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], order['price'], order['variety']), ('130', '202.00', 'NORMAL'))
        self.assertNotIn(INITIAL, self.journal.state['orders'])
        self.assertEqual(self.journal.state['orders']['BUY:entry']['tp1_quantity'], 130)
        self.assertEqual(self.direct['attempt'], 1)
        return self.sell_row(order['ordertag'], 'tp1-first', self.at) | {'price': '202.00'}

    def target_fill(self, *, order='tp1-first', fill='tp1-fill', quantity=65):
        return self.fill(order, fill, 'SELL', quantity, self.at) | {'fillprice': '202.00'}

    def reopen(self):
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()

    def test_partial_target_works_at_original_limit_until_deadline_then_retries_only_owed(self):
        target = self.start_target()
        first = self.target_fill()
        self.observe(target | {'filledshares': '65'}, net=195, fills=(first,))
        deadline = self.direct['deadline']
        self.tick(bid=20195)
        self.assertIs(self.tp1, State.TARGET_WORKING)
        self.cancel.assert_not_called()
        self.assertEqual(self.direct['deadline'], deadline)
        self.assertEqual(self.sdk.call_count, 2)

        self.at = datetime.fromisoformat(deadline)
        self.trader._process_clock_event(self.at)
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('tp1-first', 'NORMAL')
        terminal = target | {'status': 'cancelled', 'filledshares': '65'}
        self.observe(terminal, net=195, fills=(first,))
        self.assertEqual(self.direct['settled_at'], self.at.isoformat())
        self.assertEqual(self.sdk.call_count, 2)

        self.sdk.return_value = {'status': True, 'data': {'orderid': 'tp1-second'}}
        self.tick(bid=20200)
        self.assertEqual(self.direct['attempt'], 2)
        order = self.journal.state['orders'][direct_tp1_target_intent('BUY:entry', 2)]
        self.assertEqual(order['request']['quantity'], 65)
        self.assertEqual(self.journal.state['orders']['BUY:entry']['tp1_quantity'], 130)

    def test_racing_fill_and_missing_trade_evidence_keep_the_slot_through_restart(self):
        target = self.start_target(timeout=True)
        intent = direct_tp1_target_intent('BUY:entry', 1)
        self.assertEqual(self.journal.state['orders'][intent]['phase'], 'UNKNOWN')
        self.reopen()
        self.observe(target | {'ordertag': 'other-order'}, net=260)
        self.assertEqual(self.journal.state['orders'][intent]['phase'], 'UNKNOWN')
        self.tick(bid=20200)
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()

        self.observe(target, net=260)
        self.assertEqual(self.journal.state['orders'][intent]['order_id'], 'tp1-first')
        self.cancel.side_effect = TimeoutError
        self.at = datetime.fromisoformat(self.direct['deadline'])
        self.trader._process_clock_event(self.at)
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('tp1-first', 'NORMAL')
        self.assertEqual(self.journal.state['cancellations']['tp1-first']['outcome'], 'UNKNOWN')
        racing = self.target_fill()
        terminal = target | {'status': 'cancelled', 'filledshares': '65'}
        self.observe(terminal, net=195)
        self.assertIsNone(self.direct['settled_at'])
        self.assertTrue(self.journal.blockers())
        self.assertEqual(self.sdk.call_count, 2)
        self.observe(terminal, net=195, fills=(racing,))
        self.assertIsNotNone(self.direct['settled_at'])
        self.assertFalse(self.journal.blockers())

        self.sdk.return_value = {'status': True, 'data': {'orderid': 'tp1-second'}}
        self.tick(bid=20200)
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '65')
        self.cancel.assert_called_once()

    def test_arming_touch_is_latched_with_an_unverified_account_and_survives_rebound(self):
        target = self.start_target(timeout=True)
        self.observe(target | {'ordertag': 'other-order'}, net=260)
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.tick(bid=19400)
        self.assertTrue(self.direct['arm_due'])
        self.cancel.assert_not_called()
        self.reopen()
        self.tick(bid=20100)
        partial = self.target_fill()
        target['filledshares'] = '65'
        self.observe(target, net=195, fills=(partial,))
        self.cancel.assert_called_once_with('tp1-first', 'NORMAL')
        self.assertEqual(self.sdk.call_count, 2)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'stop-parent'}}
        self.observe(target | {'status': 'cancelled'}, net=195, fills=(partial,))
        self.tick(bid=20100)
        stop = self.restored_row(quantity=195, trigger='188', limit='187', order_id='stop-parent')
        target['status'] = 'cancelled'
        self.observe(target, stop, net=195, fills=(partial,))
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.cancel.call_args, call('tp1-first', 'NORMAL'))

        self.tick(bid=20200)
        self.assertEqual(self.cancel.call_args_list, [
            call('tp1-first', 'NORMAL'), call('stop-parent', 'STOPLOSS'),
        ])
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'tp1-retry'}}
        self.observe(target, stop | {'status': 'cancelled'}, net=195, fills=(partial,))
        self.assertEqual(self.sdk.call_args.args[0]['quantity'], '65')
        self.assertEqual(self.journal.state['orders']['BUY:entry']['tp1_quantity'], 130)

    def test_protective_bid_after_qualifying_bid_can_predate_local_submission(self):
        target = self.start_target(exchange_lag_ms=750)
        self.tick(bid=19400, exchange_lag_ms=1250)
        quote = self.trader._live_bid.mark
        self.assertLess(quote.as_of, datetime.fromisoformat(self.direct['started_at']))
        self.assertGreater(quote.as_of, datetime.fromisoformat(self.direct['qualified_at']))
        self.assertTrue(self.direct['arm_due'])
        self.cancel.assert_not_called()
        self.observe(target, net=260)
        self.cancel.assert_called_once_with('tp1-first', 'NORMAL')

    def test_trigger_breach_interrupts_target_and_flattens_only_settled_remainder(self):
        target = self.start_target()
        first = self.target_fill()
        self.observe(target | {'filledshares': '65'}, net=195, fills=(first,))
        self.tick(bid=18800)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.cancel.assert_called_once_with('tp1-first', 'NORMAL')
        self.tick(bid=20200)
        self.assertEqual(self.sdk.call_count, 2)

        terminal = target | {'status': 'complete', 'filledshares': '130'}
        racing = self.target_fill(fill='racing')
        self.observe(terminal, net=130, fills=(first,))
        self.assertEqual(self.sdk.call_count, 2)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}
        self.observe(terminal, net=130, fills=(first, racing))
        self.tick(bid=20100)
        sell = self.journal.state['orders']['BUY:entry:flatten']['request']
        self.assertEqual((sell['quantity'], sell['reason']), (130, BSL_EXIT))
        self.assertNotIn(INITIAL, self.journal.state['orders'])

    def test_full_direct_target_arms_ratchet_before_tp2_can_finish_same_trade(self):
        target = self.start_target() | {'status': 'complete', 'filledshares': '130'}
        tp1_fill = self.target_fill(quantity=130)
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'ratchet'}}
        self.observe(target, net=130, fills=(tp1_fill,))
        self.tick(bid=20500)
        ratchet = self.restored_row(quantity=130, trigger='200', limit='199', order_id='ratchet')
        self.assertIsNone(self.direct['ratchet_armed_at'])
        self.observe(target, ratchet, net=130, fills=(tp1_fill,))
        self.assertEqual(self.direct['ratchet_armed_at'], self.at.isoformat())
        self.cancel.assert_not_called()

        self.tick(bid=20500)
        self.cancel.assert_called_once_with('ratchet', 'STOPLOSS')
        ratchet['status'] = 'cancelled'
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'tp2-target'}}
        self.observe(target, ratchet, net=130, fills=(tp1_fill,))
        order = self.sdk.call_args.args[0]
        self.assertEqual((order['quantity'], order['price']), ('130', '205.00'))
        tp2 = self.sell_row(order['ordertag'], 'tp2-target', self.at, status='complete', filled=130)
        tp2['price'] = '205.00'
        self.observe(target, ratchet, tp2, net=0, fills=(tp1_fill,))
        self.assertEqual(self.trader.active_position_id, 'entry-order')
        self.assertTrue(self.journal.blockers())
        tp2_fill = self.target_fill(order='tp2-target', fill='tp2-fill', quantity=130) | {'fillprice': '205.00'}
        self.observe(target, ratchet, tp2, net=0, fills=(tp1_fill, tp2_fill))
        self.assertIsNone(self.trader.active_position_id)
        self.assertFalse(self.journal.blockers())
        self.assertIn('one-use', self.journal.entry_block_reason())


class LiveEngineArmedTp1ProtectionTests(LiveEngineTp1Fixture, unittest.TestCase):
    automatic_flatten = True

    def test_breach_while_target_fills_are_unverified_survives_rebound_and_flattens_remainder(self):
        self.trader.position_manager.first_trade_lots = 4
        self.arm_initial(quantity=260)
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target(net=260, target_quantity=130)
        partial = target | {'filledshares': '65'}
        first = self.fill('tp1-target', 'first-tp1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(partial, net=195)  # The order count arrives before its trade.
        self.assertIsNone(self.trader.broker_account_view(self.at))

        self.tick(bid=18800)
        objective = self.journal.state['flatten']
        self.assertEqual(objective['reason'], BSL_EXIT)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.tick(bid=20200)
        self.assertEqual(self.journal.state['flatten'], objective)
        self.snapshot(partial, net=195, fills=(first,))
        self.assertLess(self.at, datetime.fromisoformat(self.handoff['deadline']))
        self.assertEqual(self.cancel.call_args_list, [
            call('stop-parent', 'STOPLOSS'), call('tp1-target', 'NORMAL'),
        ])
        self.assertEqual(self.sdk.call_count, 3)

        complete = partial | {'status': 'complete', 'filledshares': '130'}
        racing = self.fill('tp1-target', 'racing-tp1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(complete, net=130, fills=(first,))
        self.assertEqual(self.sdk.call_count, 3)
        self.assertTrue(self.journal.blockers())
        self.snapshot(complete, net=130, fills=(first, racing))
        self.tick(bid=20200)

        orders = self.journal.state['orders']
        self.assertNotIn(f'{HANDOFF}/restore', orders)
        flatten = orders['BUY:entry:flatten']['request']
        self.assertEqual((flatten['side'], flatten['quantity'], flatten['reason']), ('SELL', 130, BSL_EXIT))
        self.assertEqual(self.cancel.call_count, 2)
        self.assertEqual(self.sdk.call_count, 4)


class LiveEngineTp1Tests(LiveEngineTp1Fixture, unittest.TestCase):
    def test_exact_bid_opens_tp1_and_only_confirmed_fills_earn_a_ratchet(self):
        self.arm_initial()
        self.tick(bid=20195)
        self.assertIs(self.tp1, State.IDLE)
        self.cancel.assert_not_called()
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target()
        target.update(status='complete', filledshares='65')
        fill = self.fill('tp1-target', 'target-1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(target, net=65)
        self.assertEqual(self.sdk.call_count, 3)
        self.tick(bid=20200)
        self.snapshot(target, net=65, fills=(fill,))
        self.assertIs(self.tp1, State.RESTORE_PENDING)
        self.assertIs(self.protection.state, BslState.PENDING)
        ratchet = self.restored_row(quantity=65, trigger='200.00', limit='199.00')
        self.assertNotIn('protection_end', self.handoff)
        with self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs:
            self.snapshot(target, ratchet, net=65, fills=(fill,))
            self.assertIs(self.tp1, State.RESTORED)
            self.assertIs(self.protection.state, BslState.ARMED)
            self.assertEqual(self.handoff['protection_end'], {'at': self.at.isoformat(), 'state': 'RESTORED'})
            self.tick(bid=20500)
            self.snapshot(target, ratchet, net=65, fills=(fill,))
        intervals = [line for line in logs.output if 'event=protection_interval' in line]
        self.assertEqual(len(intervals), 1)
        self.assertIn('unprotected_ms=4000.000', intervals[0])
        self.assertEqual(self.sdk.call_count, 4)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

    def test_bid_below_submitted_tp1_waits_for_deadline_then_restores_original_stop(self):
        self.arm_initial()
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target()
        self.snapshot(target)
        deadline = self.handoff['deadline']
        self.tick(bid=20195)
        self.assertIs(self.tp1, State.TARGET_WORKING)
        self.assertEqual(self.handoff['deadline'], deadline)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.at = datetime.fromisoformat(deadline)
        self.trader._process_clock_event(self.at)
        self.assertIs(self.tp1, State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel.call_args_list,
                         [call('stop-parent', 'STOPLOSS'), call('tp1-target', 'NORMAL')])
        self.assertEqual(self.sdk.call_count, 3)
        target['status'] = 'cancelled'
        self.tick(bid=20195)
        self.snapshot(target)
        self.assertIs(self.tp1, State.RESTORE_PENDING)
        stop = self.restored_row(quantity=130, trigger='188.00', limit='187.00')
        self.snapshot(target, stop)
        self.assertIs(self.tp1, State.RESTORED)
        self.assertEqual(self.handoff['protection_end']['state'], 'RESTORED')
        self.tick(bid=20200)
        self.assertIs(self.tp1, State.STOP_SETTLEMENT)
        self.assertEqual(self.cancel.call_args, call('restored-stop', 'STOPLOSS'))
        self.assertEqual(self.journal.state['orders']['BUY:entry']['tp1_quantity'], 65)
        self.assertEqual(self.sdk.call_count, 4)

    def test_stop_trigger_during_cancellation_retains_sell_ownership(self):
        self.arm_initial()
        self.cancel_initial()
        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        sell_fill = self.fill('stop-child', 'stop-1', 'SELL', 65, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=65, fills=(sell_fill,))
        self.assertIs(self.tp1, State.PROTECTIVE_EXIT)
        self.assertEqual(self.journal.state['flatten']['reason'], BSL_EXIT)
        self.assertEqual(self.sdk.call_count, 2)
        self.assertNotIn('stop_cancelled_at', self.handoff)

    def test_clock_expires_working_target_and_waits_for_a_fresh_bid_to_restore(self):
        self.arm_initial()
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target()
        self.snapshot(target)
        self.tick(bid=20200)
        self.at = datetime.fromisoformat(self.handoff['deadline'])
        self.trader._process_clock_event(self.at)
        self.assertIs(self.tp1, State.TARGET_SETTLEMENT)
        self.assertEqual(self.cancel.call_args, call('tp1-target', 'NORMAL'))
        target['status'] = 'cancelled'
        self.snapshot(target)
        self.assertEqual(self.sdk.call_count, 3)
        self.tick(bid=20200)
        self.assertIs(self.tp1, State.RESTORE_PENDING)
        self.restored_row(quantity=130, trigger='188.00', limit='187.00')

    def test_lost_cancellation_acknowledgement_resumes_the_same_handoff_after_reopen(self):
        self.arm_initial()
        self.cancel.side_effect = TimeoutError
        self.cancel_initial()
        original = self.handoff
        self.journal.close()
        self.journal = self.open_journal()
        self.reattach()
        self.trader.source.connection_generation = 2
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': 2})
        self.drain()
        self.tick(bid=20200)
        self.snapshot()
        self.assertEqual(self.handoff, original)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.confirm_cancel_and_send_target()
        self.assertEqual(self.handoff['id'], original['id'])
        self.assertEqual(self.sdk.call_count, 3)

    def test_one_lot_can_finish_flat_without_a_replacement_stop(self):
        self.arm_initial(quantity=65)
        self.cancel_initial()
        target = self.confirm_cancel_and_send_target(net=65)
        target.update(status='complete', filledshares='65')
        fill = self.fill('tp1-target', 'target-1', 'SELL', 65, self.at) | {'fillprice': '202.00'}
        self.snapshot(target, net=0, fills=(fill,))
        self.assertIs(self.tp1, State.FLAT)
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertIsNone(self.trader.active_position_id)
        self.assertFalse(self.trader.strategy.in_position)
        self.assertEqual(self.handoff['protection_end']['state'], 'FLAT')
        self.snapshot(target, net=0, fills=(fill,))
        event, = self.trader.strategy.exit_pattern_history
        self.assertEqual((event.normalized_outcome, event.is_final_exit, event.quantity, event.remaining_quantity),
                         ('TP1', True, 65, 0))
        self.assertEqual(self.sdk.call_count, 3)
