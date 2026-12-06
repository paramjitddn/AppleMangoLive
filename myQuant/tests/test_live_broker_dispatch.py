"""Exercise broker-view fencing and a stalled write through the offline engine."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import json
import logging
from threading import Event
from time import perf_counter_ns, sleep
import unittest
from unittest.mock import patch

from myQuant.live.angel_buy_cancellation import CancellationOutcome
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.broker_order_updates import BrokerUpdateEvent
from myQuant.live.bsl_protection import INITIAL_BSL_REJECTED, BslState
from myQuant.live.live_flatten import PARTIAL_BUY_EXIT
from myQuant.live.live_entry_protection import FlattenCancelDispatchResult, ProtectiveSellDispatchResult
from myQuant.live.trader import OperatorEngineEvent, RawTickEngineEvent
from myQuant.tests.test_live_engine_buy_bsl import LiveEngineBuyBslFixture
from myQuant.tests.test_live_engine_flatten import FLATTEN, LiveEngineFlattenFixture
from myQuant.tests.test_live_engine_stop_reprice import INITIAL, LiveEngineStopRepriceFixture


@contextmanager
def supersede_after_save(fixture, reserved):
    save = fixture.journal._save
    superseded = []

    def save_then_notify(state, *, required=False):
        save(state, required=required)
        if not superseded and reserved(state):
            fixture.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
            superseded.append(True)

    with patch.object(fixture.journal, '_save', side_effect=save_then_notify):
        yield
    fixture.assertEqual(superseded, [True])


class BuyDispatchTests(LiveEngineBuyBslFixture, unittest.TestCase):
    def test_revision_change_releases_only_the_unsent_buy(self):
        capital = self.journal.state['daily_risk']
        with supersede_after_save(self, lambda state: 'BUY:entry' in state['orders']):
            self.buy()
        self.sdk.assert_not_called()
        self.assertIsNone(self.trader.broker_account_view(self.at))
        saved = json.loads(self.journal.path.read_text())
        self.assertEqual(saved['orders'], {})
        self.assertIsNone(saved['entry_claim'])
        self.assertEqual(saved['daily_risk'], capital)
        self.assertTrue(self.service._pending)

        self.publish(net=0, orders=(), trades=())
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'entry-order'}}
        self.buy()
        self.sdk.assert_called_once()


class ExitDispatchTests(LiveEngineFlattenFixture, unittest.TestCase):
    def test_revision_change_releases_unsent_sell_and_preserves_flatten(self):
        self.buy_unarmed()
        with supersede_after_save(self, lambda state: FLATTEN in state['orders']):
            self.tick(bid=18000)
        self.assertEqual(self.sdk.call_count, 1)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertIsNone(self.trader.broker_account_view(self.at))

        self.publish(net=130, orders=(self.entry,), trades=self.buy_fills)
        self.assertEqual(self.sdk.call_count, 2)
        self.assert_flatten_order(130, '180')

    def test_revision_change_releases_only_the_unsent_stop_cancel(self):
        self.arm_initial()
        with supersede_after_save(self, lambda state: 'stop-parent' in state['cancellations']):
            self.trader._begin_flatten('Operator Stop', at=self.at)
        self.cancel.assert_not_called()
        self.assertNotIn('stop-parent', self.journal.state['cancellations'])
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertEqual(self.sdk.call_count, 2)

        self.snapshot()
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertEqual(self.sdk.call_count, 2)


class AmendDispatchTests(LiveEngineStopRepriceFixture, unittest.TestCase):
    def test_revision_change_releases_only_the_unsent_amendment(self):
        self.arm_initial()
        self.release_stop()
        with supersede_after_save(self, lambda state: state['orders'][INITIAL].get('amendments')):
            self.tick(bid=18200)
        self.modify_sdk.assert_not_called()
        self.assertEqual(self.attempts, [])
        self.assertIsNone(self.trader.broker_account_view(self.at))
        self.assert_unchanged_sell_slot()

        self.publish_release()
        self.modify_sdk.assert_called_once()
        self.assertEqual(self.attempts[-1]['phase'], 'PENDING')
        self.assert_unchanged_sell_slot()


class StalledProtectionDispatchTests(LiveEngineFlattenFixture, unittest.TestCase):
    def test_stalled_stop_recovers_released_sell_before_flattening_remainder(self):
        self.buy_unarmed()
        entered, release = Event(), Event()
        queued, started = {}, {}
        broker_applied_ns = None
        stop_reservation = {}
        process_event = self.trader._process_engine_event
        reason = 'Operator Flatten during stop dispatch'

        def place(payload):
            if payload['variety'] == 'NORMAL':
                return {'status': True, 'data': {'orderid': 'flatten-order'}}
            stop_reservation.update(json.loads(self.journal.path.read_text())['orders'][INITIAL])
            entered.set()
            stop_reservation['test_released'] = release.wait(10)
            raise TimeoutError('fixture stop acknowledgement lost')

        def produce_during_stall():
            try:
                self.assertTrue(entered.wait(5), 'engine never entered the stop SDK')
                self.enqueue_tick(bid=18600)
                queued['bid'] = perf_counter_ns()
                self.trader.request_flatten(reason)
                queued['flatten'] = perf_counter_ns()

                parent = self.stop_row(130) | {'status': 'complete'}
                child = self.sell_row(None, 'stop-child', self.at) | {
                    'parentorderid': 'stop-parent', 'price': '187.00',
                }
                position = dict(tradingsymbol=self.contract.symbol, symboltoken=self.contract.token,
                                exchange='NFO', producttype='INTRADAY', netqty='130')
                self.read.side_effect = lambda at: dict(
                    account_id='CLIENT', as_of=at, positions=(position,),
                    orders=(self.entry, parent, child), trades=self.buy_fills,
                )
                self.queue_refresh()
                self.service._read_once()

                sleep(2)  # Hold after enqueue to make the delay visible in the sample.
                self.assertEqual(started, {})
                self.assertIsNone(self.journal.state['flatten'])
                self.assertIsNone(self.trader.broker_account_view(self.at))
                return parent, child
            finally:
                release.set()

        def measure_application(event):
            nonlocal broker_applied_ns
            if (isinstance(event, RawTickEngineEvent)
                    and event.raw_tick['raw']['best_5_buy_data'][0]['price'] == 18600):
                started['bid'] = perf_counter_ns()
            elif isinstance(event, OperatorEngineEvent) and event.command == 'FLATTEN':
                started['flatten'] = perf_counter_ns()
            elif isinstance(event, BrokerUpdateEvent) and event.account is not None:
                queued['broker'] = round(event.published_monotonic * 1e9)
                started['broker'] = perf_counter_ns()
                process_event(event)
                broker_applied_ns = perf_counter_ns()
                return
            process_event(event)

        self.sdk.side_effect = place
        self.enqueue_tick()
        with ThreadPoolExecutor(max_workers=1) as worker, \
             self.assertLogs('myQuant.live.execution_journal', 'INFO') as logs, \
             patch('myQuant.live.trader.runtime_now', side_effect=lambda: self.at):
            producer = worker.submit(produce_during_stall)
            while not self.trader._engine_events.empty():
                measure_application(self.trader._engine_events.get_nowait())
            parent, child = producer.result(timeout=12)

        self.assertTrue(stop_reservation['test_released'])
        self.assertEqual((stop_reservation['phase'], stop_reservation['order_id']), ('UNKNOWN', None))
        self.assertEqual(self.journal.state['flatten']['reason'], reason)
        stop = self.journal.state['orders'][INITIAL]
        self.assertEqual((stop['order_id'], stop['triggered_order_id']), ('stop-parent', 'stop-child'))
        self.assertEqual(stop['request']['tag'], stop_reservation['request']['tag'])
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()

        dispatch, = [line for line in logs.output if 'kind=SELL:STOPLOSS_LIMIT' in line]
        fields = dict(part.split('=', 1) for part in dispatch.split() if '=' in part)
        self.assertEqual(fields['outcome'], 'SUBMISSION_UNKNOWN')
        entered_ns = int(fields['sdk_enter_monotonic_ns'])
        returned_ns = int(fields['sdk_return_monotonic_ns'])
        for name in ('bid', 'flatten', 'broker'):
            self.assertLessEqual(entered_ns, queued[name])
            self.assertLess(queued[name], returned_ns)
            self.assertGreaterEqual(started[name], returned_ns)
        self.assertIsNotNone(broker_applied_ns)
        logging.getLogger(__name__).info(
            '[STALLED STOP REHEARSAL] sdk_ms=%.3f bid_queue_ms=%.3f flatten_queue_ms=%.3f '
            'broker_queue_ms=%.3f broker_publish_to_applied_ms=%.3f',
            (returned_ns - entered_ns) / 1e6, (started['bid'] - queued['bid']) / 1e6,
            (started['flatten'] - queued['flatten']) / 1e6, (started['broker'] - queued['broker']) / 1e6,
            (broker_applied_ns - queued['broker']) / 1e6,
        )

        terminal = child | {'status': 'cancelled', 'filledshares': '65'}
        sold = self.fill('stop-child', 'partial', 'SELL', 65, self.at + timedelta(seconds=1)) | {
            'fillprice': '187.00',
        }
        self.publish(net=65, orders=(self.entry, parent, terminal), trades=self.buy_fills)
        self.assertEqual(self.journal.state['orders'][INITIAL]['phase'], 'ACKNOWLEDGED')
        self.assertEqual(self.sdk.call_count, 2)

        trades = (*self.buy_fills, sold)
        self.publish(net=65, orders=(self.entry, parent, terminal), trades=trades)
        self.assertEqual(self.journal.state['orders'][INITIAL]['phase'], 'TERMINAL')
        self.assertEqual(self.sdk.call_count, 2)
        self.tick(bid=18500)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '185')
        self.cancel.assert_not_called()


class ProtectiveSellWorkerFixture(LiveEngineFlattenFixture):
    protective_sell_worker = True

    def setUp(self):
        super().setUp()
        clock = patch('myQuant.live.trader.runtime_now', side_effect=lambda: self.at)
        clock.start()
        self.addCleanup(clock.stop)
        self.release = Event()
        self.addCleanup(self.trader._live_entry_protection.close_protective_sell_worker)
        self.addCleanup(self.release.set)
        self.stop_reserved = Event()

    def dispatch_tick(self, *, bid=19995):
        self.enqueue_tick(bid=bid)
        event = self.trader._engine_events.get_nowait()
        self.assertIsInstance(event, RawTickEngineEvent)
        self.trader._process_engine_event(event)

    def finish_worker(self):
        self.release.set()
        event = self.trader._engine_events.get(timeout=5)
        self.assertIsInstance(event, ProtectiveSellDispatchResult)
        self.trader._process_engine_event(event)
        self.assertFalse(self.trader._live_entry_protection.protective_sell_pending)
        return event.result

    def finish_cancel(self):
        self.release.set()
        event = self.trader._engine_events.get(timeout=5)
        self.assertIsInstance(event, FlattenCancelDispatchResult)
        self.trader._process_engine_event(event)
        self.assertFalse(self.trader._live_entry_protection.protective_sell_pending)
        return event


class InitialStopWorkerTests(ProtectiveSellWorkerFixture, unittest.TestCase):
    def start_blocked_stop(self):
        self.buy_unarmed()

        def place(payload):
            if payload['variety'] == 'NORMAL':
                return {'status': True, 'data': {'orderid': 'flatten-order'}}
            self.stop_reserved.set()
            self.release.wait(10)
            raise TimeoutError('fixture SDK lost the stop acknowledgement')

        self.sdk.side_effect = place
        self.tick()
        self.assertTrue(self.stop_reserved.wait(5))
        self.assertTrue(self.trader._live_entry_protection.protective_sell_pending)
        saved = json.loads(self.journal.path.read_text())['orders'][INITIAL]
        self.assertEqual((saved['phase'], saved['order_id']), ('UNKNOWN', None))
        return saved['request']['tag']

    def test_engine_processes_bid_and_flatten_before_sdk_returns(self):
        stop_tag = self.start_blocked_stop()
        self.enqueue_tick(bid=18600)
        bid_queued = perf_counter_ns()
        reason = 'Operator Flatten during worker dispatch'
        self.trader.request_flatten(reason)
        flatten_queued = perf_counter_ns()
        parent = self.stop_row(130) | {'status': 'complete'}
        child = self.sell_row(None, 'stop-child', self.at) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        orders = (self.entry, parent, child)
        position = dict(tradingsymbol=self.contract.symbol, symboltoken=self.contract.token,
                        exchange='NFO', producttype='INTRADAY', netqty='130')
        self.read.side_effect = lambda at: dict(
            account_id='CLIENT', as_of=at, positions=(position,), orders=orders, trades=self.buy_fills,
        )
        self.queue_refresh()
        self.service._read_once()

        queue = self.trader._engine_events
        bid = queue.get_nowait()
        self.assertIsInstance(bid, RawTickEngineEvent)
        bid_started = perf_counter_ns()
        self.trader._process_engine_event(bid)
        self.assertEqual(self.trader._live_bid.mark.bid_price, 186)
        command = queue.get_nowait()
        self.assertIsInstance(command, OperatorEngineEvent)
        flatten_started = perf_counter_ns()
        self.trader._process_engine_event(command)
        self.assertEqual(json.loads(self.journal.path.read_text())['flatten']['reason'], reason)
        account = queue.get_nowait()
        self.assertIsInstance(account, BrokerUpdateEvent)
        account_started = perf_counter_ns()
        self.trader._process_engine_event(account)
        account_applied = perf_counter_ns()
        self.assertEqual(self.trader.broker_account_status(self.at).revision, account.revision)
        self.assertEqual(self.journal.state['orders'][INITIAL]['phase'], 'UNKNOWN')
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()

        sleep(2)  # Keep the same injected delay as the synchronous reference.
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        timing = result.sdk_timing
        self.assertTrue(timing.raised)
        self.assertLess(account_applied, timing.returned_ns)
        published_ns = round(account.published_monotonic * 1e9)
        logging.getLogger(__name__).info(
            '[INITIAL STOP WORKER REHEARSAL] sdk_ms=%.3f bid_queue_ms=%.3f flatten_queue_ms=%.3f '
            'broker_queue_ms=%.3f broker_publish_to_applied_ms=%.3f',
            (timing.returned_ns - timing.entered_ns) / 1e6, (bid_started - bid_queued) / 1e6,
            (flatten_started - flatten_queued) / 1e6, (account_started - published_ns) / 1e6,
            (account_applied - published_ns) / 1e6,
        )

        self.assertTrue(self.service._pending)
        self.publish(net=130, orders=orders, trades=self.buy_fills)
        stop = self.journal.state['orders'][INITIAL]
        self.assertEqual(stop['request']['tag'], stop_tag)
        self.assertEqual((stop['order_id'], stop['triggered_order_id']), ('stop-parent', 'stop-child'))
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)

        terminal = child | {'status': 'cancelled', 'filledshares': '65'}
        sold = self.fill('stop-child', 'partial', 'SELL', 65, self.at + timedelta(seconds=1)) | {
            'fillprice': '187.00',
        }
        self.publish(net=65, orders=(self.entry, parent, terminal), trades=self.buy_fills)
        self.assertEqual(self.sdk.call_count, 2)
        self.publish(net=65, orders=(self.entry, parent, terminal), trades=(*self.buy_fills, sold))
        self.assertEqual(self.sdk.call_count, 2)
        self.dispatch_tick(bid=18500)
        self.assertIs(self.finish_worker().outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '185')
        self.cancel.assert_not_called()

    def test_stale_revision_before_sdk_removes_only_the_unsent_stop(self):
        self.buy_unarmed()
        placement = self.trader._live_entry_protection.placement
        place = placement.place_protection

        def delayed(*args, **kwargs):
            self.stop_reserved.set()
            self.release.wait(10)
            return place(*args, **kwargs)

        with patch.object(placement, 'place_protection', side_effect=delayed):
            self.tick()
            self.assertTrue(self.stop_reserved.wait(5))
            self.assertIn(INITIAL, self.journal.state['orders'])
            self.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
            self.trader.request_flatten('Operator Flatten before SDK entry')
            self.drain()
            flatten = self.journal.state['flatten']
            self.assertIsNotNone(flatten)
            result = self.finish_worker()

        self.assertIs(result.outcome, PlacementOutcome.NOT_SENT)
        self.assertIn('superseded', result.reason)
        self.assertIsNone(result.sdk_timing)
        self.sdk.assert_called_once()  # Only the BUY.
        saved = json.loads(self.journal.path.read_text())
        self.assertNotIn(INITIAL, saved['orders'])
        self.assertEqual(saved['flatten'], flatten)
        self.assertTrue(self.service._pending)

    def test_shutdown_waits_for_inflight_result_and_leaves_timeout_unresolved(self):
        tag = self.start_blocked_stop()
        self.trader.is_live_rehearsal = True
        self.trader._shutdown_complete = Event()
        self.assertTrue(self.trader.stop('Rehearsal stop during SDK call'))
        self.drain()
        self.assertTrue(self.trader.is_running)
        self.assertTrue(self.trader._live_entry_protection.protective_sell_pending)
        self.assertEqual(self.journal.state['flatten']['reason'], 'Rehearsal stop during SDK call')

        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        self.assertFalse(self.trader.is_running)
        action = json.loads(self.journal.path.read_text())['orders'][INITIAL]
        self.assertEqual((action['phase'], action['request']['tag']), ('UNKNOWN', tag))
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_not_called()

    def test_worker_stop_rejection_waits_for_a_new_verified_view_before_flatten(self):
        self.buy_unarmed()
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': False, 'errorcode': 'AB1008', 'data': None}
        self.dispatch_tick()
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.REJECTED)
        self.assertEqual(self.journal.state['flatten']['reason'], INITIAL_BSL_REJECTED)
        self.assertEqual(self.sdk.call_count, 2)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])

        def place_fallback(_):
            self.stop_reserved.set()
            self.release.wait(5)
            return {'status': True, 'data': {'orderid': 'flatten-order'}}

        self.release.clear()
        self.sdk.side_effect = place_fallback
        self.publish(net=130, orders=(self.entry,), trades=self.buy_fills)
        self.assertTrue(self.stop_reserved.wait(5))
        outcome = self.finish_worker()
        self.assertIs(outcome.outcome, PlacementOutcome.ACKNOWLEDGED)
        order = self.assert_flatten_order(130, '199.95')
        self.publish(net=130, orders=(self.entry, order), trades=self.buy_fills)
        self.assertEqual(self.sdk.call_count, 3)
        self.cancel.assert_not_called()

    def test_worker_acknowledgement_stays_pending_until_broker_verifies_stop(self):
        self.buy_unarmed()
        self.sdk.side_effect = self.respond
        self.dispatch_tick()
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertIs(self.protection.state, BslState.PENDING)
        self.publish(net=130, orders=(self.entry, self.stop_row(130)), trades=self.buy_fills)
        self.assertIs(self.protection.state, BslState.ARMED)
        self.assertEqual(self.sdk.call_count, 2)


class FlattenWorkerTests(ProtectiveSellWorkerFixture, unittest.TestCase):
    def settle_initial_stop_partially(self):
        self.buy_unarmed()
        self.sdk.side_effect = self.respond
        self.dispatch_tick()
        self.assertIs(self.finish_worker().outcome, PlacementOutcome.ACKNOWLEDGED)
        self.release.clear()
        parent = self.stop_row(130)
        self.publish(net=130, orders=(self.entry, parent), trades=self.buy_fills)
        parent['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, status='cancelled', filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        sold = self.fill('stop-child', 'partial', 'SELL', 65, self.at + timedelta(seconds=1)) | {
            'fillprice': '187.00',
        }
        orders = (self.entry, parent, child)
        trades = (*self.buy_fills, sold)
        self.publish(net=65, orders=orders, trades=trades)
        self.assertEqual(self.journal.state['orders'][INITIAL]['phase'], 'TERMINAL')
        self.assertEqual(self.sdk.call_count, 2)
        return orders, trades

    def test_stalled_flatten_keeps_engine_responsive_and_settles_through_broker_view(self):
        orders, trades = self.settle_initial_stop_partially()

        def stalled(payload):
            self.stop_reserved.set()
            self.release.wait(10)
            raise TimeoutError('fixture lost the Flatten acknowledgement')

        self.sdk.side_effect = stalled
        self.tick(bid=18500)
        self.assertTrue(self.stop_reserved.wait(5))
        original = json.loads(self.journal.path.read_text())
        reservation = original['orders'][FLATTEN]
        row = self.assert_flatten_order(65, '185', status='open')
        self.assertEqual((reservation['phase'], reservation['order_id']), ('UNKNOWN', None))
        self.assertEqual(reservation['request']['tag'], row['ordertag'])

        start = perf_counter_ns()
        self.tick(bid=18400)
        self.assertEqual(self.trader._live_bid.mark.bid_price, 184)
        self.trader.request_flatten('Repeat operator Flatten while send is outstanding')
        self.drain()
        revision = self.trader.broker_account_status(self.at).revision
        self.publish(net=65, orders=(*orders, row), trades=trades)
        applied = perf_counter_ns()
        self.assertGreater(self.trader.broker_account_status(self.at).revision, revision)
        self.assertEqual(self.journal.state['flatten'], original['flatten'])
        self.assertEqual(self.journal.state['orders'][FLATTEN], reservation)
        self.assertTrue(self.trader.is_running)
        self.assertEqual(self.sdk.call_count, 3)

        sleep(2)
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.SUBMISSION_UNKNOWN)
        timing = result.sdk_timing
        self.assertLess(applied, timing.returned_ns)
        logging.getLogger(__name__).info(
            '[FLATTEN WORKER REHEARSAL] sdk_ms=%.3f queued_work_applied_ms=%.3f',
            (timing.returned_ns - timing.entered_ns) / 1e6, (applied - start) / 1e6,
        )

        self.assertTrue(self.service._pending)
        self.publish(net=65, orders=(*orders, row), trades=trades)
        recovered = self.journal.state['orders'][FLATTEN]
        self.assertEqual((recovered['order_id'], recovered['request']['tag']),
                         ('flatten-order', reservation['request']['tag']))
        terminal = row | {'status': 'complete', 'filledshares': '65'}
        self.publish(net=0, orders=(*orders, terminal), trades=trades)
        self.assertTrue(self.trader.is_running)
        self.assertIsNotNone(self.journal.state['flatten'])

        fill = self.fill('flatten-order', 'last-exit', 'SELL', 65, self.at) | {'fillprice': '185.00'}
        self.publish(net=0, orders=(*orders, terminal), trades=(*trades, fill))
        self.assertEqual(self.journal.state['orders'][FLATTEN]['phase'], 'TERMINAL')
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIs(self.protection.state, BslState.FLAT)
        self.assertIsNone(self.trader.active_position_id)
        self.assertEqual(self.sdk.call_count, 3)
        self.cancel.assert_not_called()

    @contextmanager
    def hold_flatten_before_sdk(self):
        self.buy_unarmed()
        placement = self.trader._live_entry_protection.placement
        place = placement.place

        def delayed(*args, **kwargs):
            self.stop_reserved.set()
            self.release.wait(10)
            return place(*args, **kwargs)

        with patch.object(placement, 'place', side_effect=delayed):
            self.tick(bid=18000)
            self.assertTrue(self.stop_reserved.wait(5))
            self.assertEqual(self.journal.state['orders'][FLATTEN]['phase'], 'UNKNOWN')
            self.sdk.assert_called_once()  # Only the BUY has reached the SDK.
            yield self.journal.state['flatten']

    def assert_unsent_flatten_can_be_reassessed(self, objective, result, reason):
        self.assertIs(result.outcome, PlacementOutcome.NOT_SENT)
        self.assertIn(reason, result.reason)
        self.assertIsNone(result.sdk_timing)
        self.sdk.assert_called_once()
        saved = json.loads(self.journal.path.read_text())
        self.assertNotIn(FLATTEN, saved['orders'])
        self.assertEqual(saved['flatten'], objective)

        self.at += timedelta(seconds=self.trader.config['feed_health']['live_bid_max_age_sec'])
        self.publish(net=130, orders=(self.entry,), trades=self.buy_fills)
        self.dispatch_tick(bid=17900)
        self.assertIs(self.finish_worker().outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_count, 2)
        self.assert_flatten_order(130, '179')

    def test_broker_revision_change_proves_flatten_unsent(self):
        with self.hold_flatten_before_sdk() as objective:
            self.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
            self.drain()
            result = self.finish_worker()
        self.assert_unsent_flatten_can_be_reassessed(objective, result, 'Broker account view was superseded')

    def test_expired_bid_proves_flatten_unsent(self):
        with self.hold_flatten_before_sdk() as objective:
            age = self.trader.config['feed_health']['live_bid_max_age_sec']
            self.at += timedelta(seconds=age, milliseconds=1)
            result = self.finish_worker()
        self.assert_unsent_flatten_can_be_reassessed(objective, result, 'Flatten bid expired')

    def test_repeated_flatten_does_not_revoke_its_unsent_limit(self):
        with self.hold_flatten_before_sdk() as objective:
            self.trader.request_flatten('Repeated command')
            self.drain()
            result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.journal.state['flatten'], objective)
        self.assertEqual(self.sdk.call_count, 2)
        self.assert_flatten_order(130, '180')


class FlattenStopCancelWorkerTests(ProtectiveSellWorkerFixture, unittest.TestCase):
    def arm_with_worker(self):
        self.buy_unarmed()
        self.sdk.side_effect = self.respond
        self.dispatch_tick()
        self.assertIs(self.finish_worker().outcome, PlacementOutcome.ACKNOWLEDGED)
        self.release.clear()
        self.stop = self.stop_row(130)
        self.snapshot()
        self.assertIs(self.protection.state, BslState.ARMED)
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}

    def request_flatten(self):
        self.trader.request_flatten('Operator Flatten')
        event = self.trader._engine_events.get_nowait()
        self.assertIsInstance(event, OperatorEngineEvent)
        self.trader._process_engine_event(event)

    def start_blocked_cancel(self, *, timeout=False):
        self.arm_with_worker()

        def cancel(order_id, variety):
            self.stop_reserved.set()
            self.release.wait(10)
            if timeout:
                raise TimeoutError('fixture cancellation response lost')
            return self.accept_cancel(order_id, variety)

        self.cancel.side_effect = cancel
        self.request_flatten()
        self.assertTrue(self.stop_reserved.wait(5))
        on_disk = json.loads(self.journal.path.read_text())['cancellations']['stop-parent']
        self.assertEqual(on_disk['outcome'], 'UNKNOWN')
        self.assertFalse(on_disk['resolved'])
        self.assertTrue(self.trader._live_entry_protection.protective_sell_pending)

    def test_stop_can_fill_and_settle_before_its_cancel_returns(self):
        self.start_blocked_cancel()
        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, filled=65) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        fill = self.fill('stop-child', 'racing-fill', 'SELL', 65, self.at) | {'fillprice': '187.00'}
        began = perf_counter_ns()
        self.tick(bid=18600)
        self.trader.request_flatten('Repeated Flatten while cancel is outstanding')
        self.drain()
        self.snapshot(child, net=65, fills=(fill,))
        state = self.journal.state
        self.assertEqual(state['orders'][INITIAL]['triggered_order_id'], 'stop-child')
        self.assertFalse(state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(state['flatten']['reason'], 'Operator Flatten')
        self.assertEqual(self.trader._live_bid.mark.bid_price, 186)
        self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, 65)

        child['status'] = 'cancelled'
        self.snapshot(child, net=65, fills=(fill,))
        settled = perf_counter_ns()
        state = self.journal.state
        self.assertTrue(state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(state['orders'][INITIAL]['phase'], 'TERMINAL')
        self.tick(bid=18500)
        self.assertNotIn(FLATTEN, self.journal.state['orders'])
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')

        sleep(2)
        cancel = self.finish_cancel().result
        self.assertIs(cancel.outcome, CancellationOutcome.ACKNOWLEDGED)
        self.assertLess(settled, cancel.sdk_timing.returned_ns)
        self.assertTrue(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.dispatch_tick(bid=18500)
        flatten = self.finish_worker()
        self.assertIs(flatten.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assertEqual(self.sdk.call_count, 3)
        self.assert_flatten_order(65, '185')
        logging.getLogger(__name__).info(
            '[FLATTEN STOP CANCEL REHEARSAL] sdk_ms=%.3f queued_work_applied_ms=%.3f '
            'settled_stop_to_flatten_sdk_ms=%.3f',
            (cancel.sdk_timing.returned_ns - cancel.sdk_timing.entered_ns) / 1e6,
            (settled - began) / 1e6, (flatten.sdk_timing.entered_ns - settled) / 1e6,
        )

    def test_cancel_ack_waits_for_zero_fill_settlement_and_usable_bid(self):
        self.start_blocked_cancel()
        self.assertIs(self.finish_cancel().result.outcome, CancellationOutcome.ACKNOWLEDGED)
        self.snapshot()
        self.assertFalse(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(self.sdk.call_count, 2)

        self.at += timedelta(seconds=self.trader.config['feed_health']['live_bid_max_age_sec'])
        self.stop['status'] = 'cancelled'
        self.snapshot()
        settled = perf_counter_ns()
        self.assertTrue(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertEqual(self.sdk.call_count, 2)
        self.dispatch_tick(bid=19400)
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        self.assert_flatten_order(130, '194')
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        logging.getLogger(__name__).info(
            '[FLATTEN STOP CANCEL REHEARSAL] zero_fill_settlement_to_flatten_sdk_ms=%.3f',
            (result.sdk_timing.entered_ns - settled) / 1e6,
        )

    def test_revision_change_proves_queued_stop_cancel_unsent(self):
        self.arm_with_worker()
        adapter = self.trader._live_entry_protection.cancellation
        cancel = adapter.cancel_order

        def delayed(*args, **kwargs):
            self.stop_reserved.set()
            self.release.wait(10)
            return cancel(*args, **kwargs)

        with patch.object(adapter, 'cancel_order', side_effect=delayed):
            self.request_flatten()
            self.assertTrue(self.stop_reserved.wait(5))
            objective = self.journal.state['flatten']
            self.assertIn('stop-parent', self.journal.state['cancellations'])
            self.service._invalidate('BROKER_ACCOUNT_REFRESH_PENDING', order_notification=True)
            self.drain()
            event = self.finish_cancel()

        self.assertIsNone(event.result)
        self.assertIn('Broker account view was superseded', event.not_sent_reason)
        self.cancel.assert_not_called()
        saved = json.loads(self.journal.path.read_text())
        self.assertEqual(saved['flatten'], objective)
        self.assertNotIn('stop-parent', saved['cancellations'])
        self.assertEqual(saved['orders'][INITIAL]['order_id'], 'stop-parent')
        self.assertTrue(self.service._pending)

    def test_cts_bid_expiry_before_sdk_keeps_the_stop_and_flatten_objective(self):
        self.arm_with_worker()
        adapter = self.trader._live_entry_protection.cancellation
        cancel = adapter.cancel_order

        def delayed(*args, **kwargs):
            self.stop_reserved.set()
            self.release.wait(10)
            return cancel(*args, **kwargs)

        self.dispatch_tick(bid=19400)
        with patch.object(adapter, 'cancel_order', side_effect=delayed):
            self.trader._begin_flatten('CTS1', at=self.at)
            self.assertTrue(self.stop_reserved.wait(5))
            objective = self.journal.state['flatten']
            self.at += timedelta(seconds=self.trader.config['feed_health']['live_bid_max_age_sec'] + 1)
            event = self.finish_cancel()

        self.assertIsNone(event.result)
        self.assertIn('authorizing Flatten bid expired', event.not_sent_reason)
        self.cancel.assert_not_called()
        self.assertEqual(self.journal.state['flatten'], objective)
        self.assertNotIn('stop-parent', self.journal.state['cancellations'])
        self.assertEqual(self.journal.state['orders'][INITIAL]['order_id'], 'stop-parent')

    def test_cancel_timeout_retains_original_stop_and_blocks_duplicate_requests(self):
        self.start_blocked_cancel(timeout=True)
        self.assertIs(self.finish_cancel().result.outcome, CancellationOutcome.UNKNOWN)
        self.snapshot()
        self.tick(bid=19500)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')
        self.assertEqual(self.sdk.call_count, 2)
        state = self.journal.state
        self.assertIsNotNone(state['flatten'])
        self.assertEqual(state['orders'][INITIAL]['phase'], 'ACKNOWLEDGED')
        self.assertEqual(state['cancellations']['stop-parent']['outcome'], 'UNKNOWN')
        self.assertFalse(state['cancellations']['stop-parent']['resolved'])

    def test_worker_stays_open_when_broker_reports_flat_before_cancel_returns(self):
        self.start_blocked_cancel()
        self.stop['status'] = 'complete'
        child = self.sell_row(None, 'stop-child', self.at, status='complete', filled=130) | {
            'parentorderid': 'stop-parent', 'price': '187.00',
        }
        fill = self.fill('stop-child', 'full', 'SELL', 130, self.at) | {'fillprice': '187.00'}
        self.snapshot(child, net=0, fills=(fill,))
        self.assertTrue(self.journal.state['cancellations']['stop-parent']['resolved'])
        self.assertTrue(self.trader.is_running)
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertIn('A protective broker write is still outstanding', self.trader.completion_blockers)
        self.assertNotIn('completed_at', self.journal.state['orders']['BUY:entry'])

        self.assertIs(self.finish_cancel().result.outcome, CancellationOutcome.ACKNOWLEDGED)
        self.snapshot(child, net=0, fills=(fill,))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIn('completed_at', self.journal.state['orders']['BUY:entry'])
        self.assertEqual(self.sdk.call_count, 2)
        self.cancel.assert_called_once_with('stop-parent', 'STOPLOSS')


class PartialBuyFlattenWorkerTests(ProtectiveSellWorkerFixture, unittest.TestCase):
    buy_working_seconds = 6

    def publish_partial_buy(self):
        self.sdk.side_effect = self.respond
        self.buy()
        first = self.fill('entry-order', 'first-partial', 'BUY', 65, self.at)
        working = self.entry_row(65, 'open')
        self.sdk.side_effect = None
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'flatten-order'}}
        self.publish(net=65, orders=(working,), trades=(first,))
        self.assertEqual(self.journal.state['flatten']['reason'], PARTIAL_BUY_EXIT)
        self.assertTrue(self.stop_reserved.wait(5))
        self.assertTrue(self.trader._live_entry_protection.protective_sell_pending)
        return working, first

    def hold_cancel(self, *, timeout=False):
        def cancel(order_id, variety):
            self.stop_reserved.set()
            self.release.wait(10)
            if timeout:
                raise TimeoutError('fixture lost BUY cancellation response')
            return self.accept_cancel(order_id, variety)

        self.cancel.side_effect = cancel

    def assert_flatten_order_completes(self, entry, buys, quantity):
        self.dispatch_tick(bid=19500)
        result = self.finish_worker()
        self.assertIs(result.outcome, PlacementOutcome.ACKNOWLEDGED)
        row = self.assert_flatten_order(quantity, '195', status='complete', filled=quantity)
        self.assertNotIn(INITIAL, self.journal.state['orders'])
        self.publish(net=0, orders=(entry, row), trades=buys)
        self.assertIsNotNone(self.journal.state['flatten'])
        self.assertTrue(self.trader.is_running)

        sold = self.fill('flatten-order', 'exit', 'SELL', quantity, self.at) | {'fillprice': '195.00'}
        self.publish(net=0, orders=(entry, row), trades=(*buys, sold))
        self.assertIsNone(self.journal.state['flatten'])
        self.assertIsNone(self.trader.active_position_id)
        self.assertEqual(self.sdk.call_count, 2)  # One BUY and one reduce-only LIMIT.
        return result

    def check_partial_abort(self, late_fill):
        self.hold_cancel(timeout=late_fill)
        working, first = self.publish_partial_buy()
        saved = json.loads(self.journal.path.read_text())
        self.assertEqual(saved['flatten']['reason'], PARTIAL_BUY_EXIT)
        self.assertEqual(saved['cancellations']['entry-order']['outcome'], 'UNKNOWN')
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        began = perf_counter_ns()
        self.tick(bid=19600)
        self.assertEqual(self.trader._live_bid.mark.bid_price, 196)
        self.trader.request_flatten('Operator repeats Flatten')
        self.drain()
        self.assertEqual(self.journal.state['flatten'], saved['flatten'])

        quantity = 130 if late_fill else 65
        terminal = working | {'status': 'complete' if late_fill else 'cancelled', 'filledshares': str(quantity)}
        fills = (first,)
        if late_fill:
            racing = self.fill('entry-order', 'racing-fill', 'BUY', 65, self.at) | {'fillprice': '198.00'}
            fills = (*fills, racing)
            self.publish(net=quantity, orders=(terminal,), trades=(first,))
            self.assertFalse(self.journal.state['cancellations']['entry-order']['resolved'])
        self.publish(net=quantity, orders=(terminal,), trades=fills)
        applied = perf_counter_ns()
        self.assertTrue(self.journal.state['cancellations']['entry-order']['resolved'])
        self.assertEqual(self.trader.position_manager.positions['entry-order'].current_quantity, quantity)
        self.tick(bid=19500)
        self.sdk.assert_called_once()

        cancellation = self.finish_cancel().result
        expected = CancellationOutcome.UNKNOWN if late_fill else CancellationOutcome.ACKNOWLEDGED
        self.assertIs(cancellation.outcome, expected)
        self.assertLess(applied, cancellation.sdk_timing.returned_ns)
        self.assertTrue(self.journal.state['cancellations']['entry-order']['resolved'])
        result = self.assert_flatten_order_completes(terminal, fills, quantity)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        logging.getLogger(__name__).info(
            '[PARTIAL BUY FLATTEN REHEARSAL] quantity=%d cancel_sdk_ms=%.3f '
            'queued_work_applied_ms=%.3f buy_settlement_to_flatten_sdk_ms=%.3f',
            quantity, (cancellation.sdk_timing.returned_ns - cancellation.sdk_timing.entered_ns) / 1e6,
            (applied - began) / 1e6, (result.sdk_timing.entered_ns - applied) / 1e6,
        )

    def test_remainder_cancelled_flattens_all_65(self):
        self.check_partial_abort(late_fill=False)

    def test_racing_fill_and_cancel_timeout_flatten_all_130(self):
        self.check_partial_abort(late_fill=True)

    def test_buy_settlement_before_sdk_prevents_cancel_but_keeps_flatten(self):
        adapter = self.trader._live_entry_protection.cancellation
        cancel = adapter.cancel_order

        def delayed(*args, **kwargs):
            self.stop_reserved.set()
            self.release.wait(10)
            return cancel(*args, **kwargs)

        with patch.object(adapter, 'cancel_order', side_effect=delayed):
            working, first = self.publish_partial_buy()
            terminal = working | {'status': 'complete', 'filledshares': '130'}
            racing = self.fill('entry-order', 'racing-fill', 'BUY', 65, self.at)
            fills = (first, racing)
            self.publish(net=130, orders=(terminal,), trades=fills)
            event = self.finish_cancel()
        self.assertIsNone(event.result)
        self.assertIn('superseded', event.not_sent_reason)
        self.cancel.assert_not_called()
        self.assertNotIn('entry-order', self.journal.state['cancellations'])
        self.assertEqual(self.journal.state['orders']['BUY:entry']['phase'], 'TERMINAL')
        self.assertEqual(self.journal.state['flatten']['reason'], PARTIAL_BUY_EXIT)
        self.assert_flatten_order_completes(terminal, fills, 130)

    def test_timeout_with_buy_still_working_keeps_flatten_waiting(self):
        self.hold_cancel(timeout=True)
        working, first = self.publish_partial_buy()
        self.assertIs(self.finish_cancel().result.outcome, CancellationOutcome.UNKNOWN)
        self.publish(net=65, orders=(working,), trades=(first,))
        self.tick(bid=19500)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.sdk.assert_called_once()
        self.assertFalse(self.journal.state['cancellations']['entry-order']['resolved'])
        self.assertEqual(self.journal.state['flatten']['reason'], PARTIAL_BUY_EXIT)

    def test_zero_fill_withdrawal_keeps_its_existing_late_fill_path(self):
        self.sdk.side_effect = self.respond
        self.buy()
        self.publish(net=0, orders=(self.entry_row(0, 'open'),), trades=())
        self.at += timedelta(seconds=self.buy_working_seconds)
        self.trader._process_clock_event(self.at)
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
        self.assertIn('buy_deadline', self.journal.state['cancellations']['entry-order'])

        first = self.fill('entry-order', 'late-first', 'BUY', 65, self.at)
        self.publish(net=65, orders=(self.entry_row(65, 'open'),), trades=(first,))
        self.assertIsNone(self.journal.state['flatten'])
        self.publish(net=65, orders=(self.entry_row(65, 'cancelled'),), trades=(first,))
        self.dispatch_tick(bid=19500)
        self.assertIs(self.finish_worker().outcome, PlacementOutcome.ACKNOWLEDGED)
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['variety'], payload['quantity']), ('STOPLOSS', '65'))
        self.cancel.assert_called_once_with('entry-order', 'NORMAL')
