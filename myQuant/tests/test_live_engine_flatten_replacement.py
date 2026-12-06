"""Drive the same replacement path from the engine's direct flatten LIMIT."""
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from myQuant.live.angel_buy_cancellation import AngelOrderCancellation
from myQuant.live.angel_policy import IST
from myQuant.live.bsl_protection import BslState
from myQuant.live.execution_journal import JournalError
from myQuant.live.stop_replacement import ReplaceStatus, advance_protective_replacement
from myQuant.tests.test_live_engine_flatten import FLATTEN, LiveEngineFlattenFixture
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture


REPLACEMENT = f'{FLATTEN}:replacement'


class LiveEngineFlattenReplacementTests(LiveEngineFlattenFixture, unittest.TestCase):
    def setUp(self):
        self.modify_sdk = Mock(return_value={'status': False, 'errorcode': 'AB1008', 'data': None})
        self.price_floor = Mock(return_value='172')
        self.modification_unavailable = Mock(return_value=False)
        super().setUp()
        self.arm_initial(additional_ids={REPLACEMENT: 'replacement-order'})
        times = self.trader.strategy.get_effective_session_times
        times.return_value = (times.return_value[0], self.at.astimezone(IST).time())
        self.trader._process_clock_event(self.at)
        self.stop['status'] = 'cancelled'
        self.snapshot()
        self.tick(bid=18000)
        self.old_exit = self.assert_flatten_order(130, '180')
        self.sell_fills = ()
        self.publish_exit()

    def reattach(self, gap='1'):
        self.client.modifyOrder = self.modify_sdk
        super().reattach(gap, protective_price_floor=self.price_floor,
                         protective_modification_unavailable=self.modification_unavailable)

    @property
    def plan(self):
        return self.journal.state['orders'][FLATTEN].get('replacement')

    def publish_exit(self, *extra, net=130, **changes):
        self.old_exit.update(updatetime=self.at.astimezone(IST).strftime('%d-%b-%Y %H:%M:%S'), **changes)
        self.snapshot(self.old_exit, *extra, net=net, fills=self.sell_fills)

    def start_cancel(self):
        self.tick(bid=17500)
        self.publish_exit()
        self.assertEqual(self.journal.state['orders'][FLATTEN]['amendments'][-1]['phase'], 'REJECTED')
        self.assertIsNone(self.plan)
        self.modification_unavailable.return_value = True
        self.tick(bid=17400)
        self.assertEqual(self.plan['intent_id'], REPLACEMENT)
        self.assertIsNone(self.plan['settled_at'])
        self.assertEqual(self.cancel.call_args_list,
                         [call('stop-parent', 'STOPLOSS'), call('flatten-order', 'NORMAL')])

    def reopen(self):
        self.journal.close()
        self.journal = self.open_journal()
        self.assertIsNone(self.journal.fault)
        self.reattach()
        generation = self.trader.source.connection_generation + 1
        self.trader.source.connection_generation = generation
        self.trader._enqueue_connection_event('SUBSCRIBED', {'connection_generation': generation})
        self.drain()

    def test_session_end_replaces_only_broker_remainder_at_fresh_bid(self):
        self.start_cancel()
        broker_order, rejection = self.modification_unavailable.call_args.args
        self.assertEqual((broker_order.order_id, rejection['order_id']), ('flatten-order', 'flatten-order'))
        late = self.fill('flatten-order', 'late', 'SELL', 65, self.at) | {'fillprice': '180'}
        self.publish_exit(net=65, status='cancelled', filledshares='65')
        self.assertIsNone(self.plan['settled_at'])
        self.tick(bid=17400)
        self.sell_fills = (late,)
        with self.assertLogs('myQuant.live.stop_replacement', 'WARNING') as holds:
            self.publish_exit(net=65)
        self.assertIn('Executable bid predates broker settlement', '\n'.join(holds.output))
        self.assertIsNotNone(self.plan['settled_at'])
        self.assertEqual(self.sdk.call_count, 3)
        self.price_floor.return_value = None
        self.tick(bid=17300)
        self.assertEqual(self.sdk.call_count, 3)
        self.price_floor.return_value = '172'
        account_reads = self.read.call_count
        self.tick(bid=17300)
        self.assertEqual(self.read.call_count, account_reads)
        request = self.journal.state['orders'][REPLACEMENT]['request']
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['quantity'], Decimal(payload['price']), payload['ordertype']),
                         ('65', Decimal('173'), 'LIMIT'))
        self.assertEqual(request['reason'], 'Session End')
        self.assertEqual(self.sdk.call_count, 4)
        self.assertEqual(self.modify_sdk.call_count, 1)
        self.assertEqual(self.cancel.call_count, 2)
        final = self.fill('replacement-order', 'last', 'SELL', 65, self.at) | {'fillprice': '173'}
        self.sell_fills += (final,)
        final_order = self.sell_row(payload['ordertag'], 'replacement-order', self.at, status='complete',
                                    quantity=65, filled=65) | {'price': '173'}
        self.publish_exit(final_order, net=0)
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertIsNone(self.journal.state['flatten'])

    def test_full_fill_during_cancel_settles_without_replacement(self):
        self.start_cancel()
        self.publish_exit(net=0, status='complete', filledshares='130')
        self.assertTrue(self.trader.is_running)
        self.assertIsNone(self.plan['settled_at'])
        self.sell_fills = (self.fill('flatten-order', 'full', 'SELL', 130, self.at) | {'fillprice': '180'},)
        self.publish_exit(net=0)
        self.assertIsNotNone(self.plan['settled_at'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertFalse(self.trader.is_running)
        self.assertNotIn(REPLACEMENT, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 3)

    def test_lost_cancel_and_placement_acknowledgements_recover_the_same_intent(self):
        cancel = self.cancel.side_effect

        def cancel_with_lost_ack(order_id, variety):
            if order_id == 'flatten-order':
                raise TimeoutError
            return cancel(order_id, variety)

        self.cancel.side_effect = cancel_with_lost_ack
        self.start_cancel()
        self.assertEqual(self.journal.state['cancellations']['flatten-order']['outcome'], 'UNKNOWN')
        self.modification_unavailable = None
        self.reopen()
        self.tick(bid=17400)
        self.publish_exit()
        self.assertEqual(self.cancel.call_count, 2)
        self.assertEqual(self.sdk.call_count, 3)
        self.publish_exit(status='cancelled')
        self.sdk.side_effect = TimeoutError
        self.tick(bid=17300)
        self.assertEqual(self.journal.state['orders'][REPLACEMENT]['phase'], 'UNKNOWN')
        payload = self.sdk.call_args.args[0]
        sent = self.at
        self.reopen()
        self.tick(bid=17200)
        self.publish_exit()
        self.assertEqual(self.sdk.call_count, 4)
        row = self.sell_row(payload['ordertag'], 'recovered-replacement', sent) | {'price': '173'}
        self.publish_exit(row)
        self.assertEqual(self.journal.state['orders'][REPLACEMENT]['order_id'], 'recovered-replacement')
        self.assertEqual(self.plan['intent_id'], REPLACEMENT)
        self.assertEqual(self.sdk.call_count, 4)
        self.assertEqual(self.cancel.call_count, 2)


class ProtectiveReplacementAdmissionTests(LiveSellFixture, unittest.TestCase):
    def test_unrelated_working_sell_cannot_claim_protective_replacement(self):
        self.place_entry()
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'unrelated-order'}}
        self.sell(130, 'unrelated-sell')
        tag = self.journal.state['orders']['unrelated-sell']['request']['tag']
        row = self.sell_row(tag, 'unrelated-order', self.at)
        self.publish(net=130, orders=(self.entry_order, row), trades=self.entry_trades)
        self.trader._begin_flatten('Operator Stop', at=self.at)
        cancel = Mock()
        adapter = AngelOrderCancellation(SimpleNamespace(cancelOrder=cancel), account_id='CLIENT')
        result = advance_protective_replacement(
            self.trader, self.adapter, adapter, intent_id='unrelated-sell', replacement_intent_id='replacement',
            contract=self.contract, at=self.at, quote=None, max_quote_age_seconds=2, modification_unavailable=True,
        )
        self.assertIs(result.status, ReplaceStatus.IDLE)
        with self.assertRaisesRegex(JournalError, 'requires its exact working SELL'):
            self.journal.begin_protective_replacement(
                'unrelated-sell', 'replacement', self.trader.broker_account_view(self.at), at=self.at,
            )
        self.assertNotIn('replacement', self.journal.state['orders']['unrelated-sell'])
        cancel.assert_not_called()
        self.sdk.assert_called_once()
