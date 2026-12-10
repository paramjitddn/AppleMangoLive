"""Portable cutoff regressions using the real FILE_PAPER engine and provider."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myQuant.core.events import EntryDecision, TradingSignal
from myQuant.live.execution_contract import Fill, Side
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
from myQuant.live.trader import LiveTrader, RawTickEngineEvent
from myQuant.tests.test_execution_contract import contract
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


CUTOFF = datetime(2026, 11, 3, 9, 40, tzinfo=timezone.utc)


class CutoffExecutionTests(unittest.TestCase):
    def test_frozen_end_buffer_controls_gui_engine_and_position_cutoff(self):
        from myQuant.gui.noCamel1 import UnifiedTradingGUI

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'session.csv'
            path.write_text('timestamp,price,volume\n', encoding='utf-8')
            for buffer, expected in ((20, CUTOFF), (15, CUTOFF + timedelta(minutes=5))):
                with self.subTest(buffer=buffer):
                    config = create_config_from_defaults(RunProfile.FILE_PAPER)
                    config['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
                    config['data_source']['filepath'] = str(path)
                    self.assertEqual((config['session']['end_hour'], config['session']['end_min']), (15, 30))
                    config['session']['end_buffer_minutes'] = buffer
                    frozen = validate_and_freeze_config(config)
                    components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
                    trader = LiveTrader(frozen, components)
                    cutoff = expected.astimezone(configure_market_timezone(frozen['session']['timezone']))
                    summary = UnifiedTradingGUI._build_config_summary(None, frozen, 'DATA', 'CSV', '')
                    cutoff_line = next(line for line in summary.splitlines() if 'Session exit cutoff' in line)
                    self.assertIn(f'{cutoff:%H:%M} (15:30 less {buffer} min, Asia/Kolkata)', cutoff_line)
                    self.assertEqual(trader.strategy.get_effective_session_times()[1], cutoff.time())
                    self.assertIsNone(trader._get_session_exit_detail(expected - timedelta(seconds=1)))
                    self.assertIn(f'{cutoff:%H:%M}', trader._get_session_exit_detail(expected))
                    self.assertFalse(trader.position_manager.should_exit_for_session_end(cutoff - timedelta(seconds=1)))
                    self.assertTrue(trader.position_manager.should_exit_for_session_end(cutoff))

    def run_scenario(self, *, cancellation='immediate', clock=False, partial_exit=False,
                     calendar_clock=False, automatic_delivery=False):
        configure_market_timezone('Asia/Kolkata')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cutoff.csv'
            start = CUTOFF - timedelta(seconds=50)
            path.write_text('timestamp,price,volume\n' + ''.join(
                f'{(start + timedelta(seconds=i)).isoformat()},200,0\n'
                for i in range(55)
            ), encoding='utf-8')
            config = create_config_from_defaults(RunProfile.FILE_PAPER)
            config['instrument'].update(symbol='DataFile', instrument_type='NIFTY')
            config['data_source']['filepath'] = str(path)
            config['risk']['first_trade_lots'] = 2
            if calendar_clock:
                config['risk']['cts_timers_seconds'] = [5, 5]
            config['performance']['instrumentation_enabled'] = False
            frozen = validate_and_freeze_config(config)
            components = build_runtime_components(frozen, PRODUCTION_FACTORIES)
            components.source.file_simulator.tick_delay = 0

            def liquidity(order, price, at):
                if order.request.side == Side.BUY:
                    return 65 if order.filled_quantity == 0 else 0
                return min(65, order.remaining_quantity) if partial_exit else order.remaining_quantity

            trader = LiveTrader(frozen, components, paper_round_trip_contract=contract(),
                                paper_fill_quantity=liquidity)
            trader.skip_excel_export = True
            provider = trader.executor
            manager = trader.position_manager
            confirm = provider.confirm_cancel
            process = trader._process_engine_event
            snapshots = []
            unapplied_fill = None
            unapplied_charge = None
            delivery_time = start
            provider_fills = provider.fills
            entry_time = CUTOFF - timedelta(seconds=10 if calendar_clock else 5)

            def evaluate(tick, *, entry_health, working_entry=None):
                if working_entry is not None:
                    working_entry.allowed = True
                self.assertLess(tick.exchange_ts, CUTOFF)
                if tick.exchange_ts == entry_time:
                    self.assertTrue(entry_health.entry_allowed)
                    trader.strategy._pending_decision = EntryDecision(
                        True, 2, 12.0, 'STANDARD', 'Cutoff test entry',
                        {'entry_decision_id': 'cutoff-test'})
                    trader.strategy._stage_entry_analysis(
                        timestamp=tick.exchange_ts, price=tick.price,
                        updated_tick=tick.to_strategy_mapping(),
                        decision=trader.strategy._pending_decision)
                    return TradingSignal(action='BUY', price=200, reason='Cutoff test entry',
                                         metadata={'health_snapshot_sequence': entry_health.snapshot_sequence,
                                                   'connection_generation': entry_health.connection_generation})
                return None

            def confirmation(order_id, at, *, filled_quantity):
                if cancellation == 'delayed':
                    return provider.get_order(order_id)
                if cancellation in ('missing_fill', 'unapplied_fill'):
                    return confirm(order_id, at, filled_quantity=130)
                return confirm(order_id, at, filled_quantity=filled_quantity)

            def record(at):
                orders = provider.orders()
                snapshot = {
                    'at': at, 'shutdown': trader._shutdown_requested,
                    'quantity': sum(p.current_quantity for p in manager.positions.values()),
                    'sells': len([o for o in orders if o.request.side == Side.SELL]),
                    'blockers': trader._completion_blockers(at),
                }
                if automatic_delivery:
                    entry = next(o for o in orders if o.request.side == Side.BUY)
                    snapshot.update(
                        entry_status=entry.status.value, entry_filled=entry.filled_quantity,
                        provider_quantity=sum(p.quantity for p in provider.account(at).positions),
                        posted_entry_quantity=sum(f.quantity for f in manager.confirmed_executions
                                                  if f.order_id == entry.order_id),
                    )
                snapshots.append(snapshot)

            def process_event(event):
                nonlocal unapplied_fill, unapplied_charge, delivery_time
                if not isinstance(event, RawTickEngineEvent):
                    return process(event)
                at = event.raw_tick['exchange_timestamp']
                delivery_time = at
                if at == CUTOFF + timedelta(seconds=1):
                    entry = provider.orders()[0]
                    if cancellation == 'delayed':
                        confirm(entry.order_id, at, filled_quantity=65)
                    elif cancellation in ('missing_fill', 'unapplied_fill'):
                        before = provider.funds().charges_paid
                        unapplied_fill = Fill('late-entry', entry.order_id, provider.account_id,
                                              entry.request.contract, Side.BUY, 65, 200, CUTOFF)
                        provider.apply_execution(unapplied_fill, observed_at=at)
                        unapplied_charge = provider.funds().charges_paid - before
                post_fill = (
                    cancellation == 'missing_fill' and at == CUTOFF + timedelta(seconds=1)
                    or cancellation == 'unapplied_fill' and at == CUTOFF + timedelta(seconds=2)
                )
                if post_fill and not automatic_delivery:
                    working = trader._paper_working
                    manager.apply_confirmed_execution(
                        provider.orders()[0], unapplied_fill, paper_charge=unapplied_charge,
                        stop_distance=working.stop_distance,
                        early_failure_context=working.early_failure_context)
                    trader.strategy.update_confirmed_entry(manager.positions[working.position_id])
                if calendar_clock and at == CUTOFF - timedelta(seconds=6):
                    at += timedelta(seconds=1)
                    trader._process_clock_event(at)
                elif clock and at >= CUTOFF:
                    trader._process_clock_event(at)
                else:
                    process(event)
                if at >= entry_time:
                    record(at)

            def delivered_fills():
                # The resolver now consumes available entry executions itself.
                # Model a genuinely delayed record, rather than exposing it
                # while expecting the resolver to leave it unapplied.
                return tuple(fill for fill in provider_fills() if not (
                    cancellation == 'unapplied_fill' and fill.fill_id == 'late-entry'
                    and delivery_time < CUTOFF + timedelta(seconds=2)))

            with self.assertNoLogs('myQuant.live.trader', level='ERROR'), \
                 patch.object(provider, 'fills', side_effect=delivered_fills), \
                 patch.object(trader.strategy, 'get_entry_readiness', return_value=(True, ())), \
                 patch.object(trader.strategy, 'evaluate_tick', side_effect=evaluate), \
                 patch.object(provider, 'confirm_cancel', side_effect=confirmation), \
                 patch.object(trader, '_process_engine_event', side_effect=process_event), \
                 patch('socket.socket.connect', side_effect=AssertionError('Paper cutoff must stay offline')):
                trader.start()

            self.assertEqual(trader.finalization_errors, [])
            self.assertEqual(trader.entry_telemetry_written, 1)
            self.assertEqual(trader.entry_telemetry_dropped, 0)
            self.assertEqual(trader.completion_blockers, ())
            self.assertFalse(manager.positions)
            self.assertTrue(all(not order.working for order in provider.orders()))
            self.assertEqual(sum(o.request.side == Side.BUY for o in provider.orders()), 1)
            self.assertEqual(sum(o.request.side == Side.SELL for o in provider.orders()), 1)
            self.assertEqual(provider.funds().reserved, 0)
            funds = provider.funds()
            self.assertEqual(funds.cash, Decimal(100000) + funds.realized_gross_pnl - funds.charges_paid)
            self.assertAlmostEqual(sum(t.net_pnl for t in manager.completed_trades), float(funds.cash - 100000))
            return trader, snapshots

    def test_later_cancel_confirmation_releases_intent_then_flattens(self):
        trader, snapshots = self.run_scenario(cancellation='delayed')
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 65)
        self.assertTrue(next(s for s in snapshots if s['at'] == CUTOFF)['blockers'])

    def test_missing_execution_after_cancel_is_posted_before_flatten(self):
        trader, snapshots = self.run_scenario(cancellation='missing_fill')
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 130)

    def test_terminal_order_waits_for_position_manager_to_post_every_fill(self):
        trader, snapshots = self.run_scenario(cancellation='unapplied_fill')
        waiting = next(s for s in snapshots if s['at'] == CUTOFF + timedelta(seconds=1))
        self.assertEqual(waiting['sells'], 0)
        self.assertEqual(waiting['quantity'], 65)
        self.assertTrue(waiting['blockers'])
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 130)

    def test_terminal_entry_record_is_applied_automatically_before_flatten(self):
        trader, snapshots = self.run_scenario(
            cancellation='unapplied_fill', automatic_delivery=True)
        waiting = next(s for s in snapshots if s['at'] == CUTOFF + timedelta(seconds=1))
        self.assertEqual((waiting['entry_status'], waiting['entry_filled']), ('FILLED', 130))
        self.assertEqual(waiting['provider_quantity'], 130)
        self.assertEqual(waiting['quantity'], 65)
        self.assertEqual(waiting['posted_entry_quantity'], 65)
        self.assertEqual(waiting['sells'], 0)
        self.assertTrue(waiting['blockers'])

        settled = next(s for s in snapshots if s['at'] == CUTOFF + timedelta(seconds=2))
        self.assertEqual(settled['posted_entry_quantity'], 130)
        self.assertEqual(settled['provider_quantity'], 0)
        self.assertEqual(settled['quantity'], 0)
        self.assertEqual(settled['sells'], 1)
        self.assertFalse(settled['blockers'])
        sells = [o for o in trader.executor.orders() if o.request.side == Side.SELL]
        self.assertEqual([(o.request.quantity, o.filled_quantity) for o in sells], [(130, 130)])
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 130)

    def test_clock_cutoff_submits_exit_at_clock_time_using_fresh_quote(self):
        trader, snapshots = self.run_scenario(clock=True)
        sell = trader.executor.orders()[-1]
        self.assertEqual(sell.request.created_at, CUTOFF)
        self.assertEqual(sell.request.limit_price, 200)
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 65)
        self.assertEqual(trader._shutdown_trigger_time, CUTOFF)

    def test_later_clock_can_complete_partial_exit_without_new_quote(self):
        trader, snapshots = self.run_scenario(cancellation='missing_fill', clock=True, partial_exit=True)
        self.assertEqual(sum(t.quantity for t in trader.position_manager.completed_trades), 130)
        self.assertEqual([f.quantity for f in trader.executor.fills() if f.side == Side.SELL], [65, 65])
        self.assertEqual([f.executed_at for f in trader.executor.fills() if f.side == Side.SELL],
                         [CUTOFF + timedelta(seconds=1), CUTOFF + timedelta(seconds=2)])

    def test_clock_cts_before_cutoff_also_uses_confirmed_provider_exit(self):
        trader, snapshots = self.run_scenario(calendar_clock=True)
        trade = trader.position_manager.completed_trades[0]
        self.assertEqual(trade.exit_reason, 'CTS1')
        self.assertEqual(trade.exit_time, CUTOFF - timedelta(seconds=5))
        self.assertEqual(trade.quantity, 65)


if __name__ == '__main__':
    unittest.main()
