"""Offline live risk tests using accepted broker snapshots and a mock SDK."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.position_manager import PositionManager
from myQuant.live.angel_limit_placement import PlacementOutcome
from myQuant.live.execution_journal import JournalError
from myQuant.live.live_risk import LiveRisk
from myQuant.live.profiles.stream_live import BrokerExecutorNotEnabled
from myQuant.live.runtime_composition import CapitalObservation
from myQuant.live.stop_repricing import BrokerSellQuote
from myQuant.tests.test_execution_contract import request
from myQuant.tests.test_live_reduce_only_sell import LiveSellFixture
from myQuant.utils.config_helper import validate_and_freeze_config


class LiveRiskTests(LiveSellFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Fixed 5% examples below predate the 10% research default.
        self.trader.config["risk"]["risk_per_trade_percent"] = 5.0
        self.risk = LiveRisk(self.trader, self.contract)
        self.trader._recovery_needs_operator = False

    def cash(self, amount=100_000):
        return CapitalObservation(Decimal(amount), self.at)

    def mark(self, price='188', quantity=65):
        return BrokerSellQuote(self.contract.symbol, self.contract.token, self.contract.exchange,
                               self.at, price, quantity)

    def submit(self, stop='188'):
        return self.risk.submit_entry(
            self.adapter, request(account_id='CLIENT', created_at=self.at), at=self.at, capital=self.cash(),
            adverse_exit_price=stop, request_refresh=self.queue_refresh,
        )

    def test_budget_is_enforced_before_buy_and_baseline_is_saved_before_dispatch(self):
        with self.assertRaisesRegex(JournalError, 'exceeds the live risk or funding budget'):
            self.submit(stop='100')
        self.sdk.assert_not_called()
        self.assertIsNone(self.journal.state['entry_claim'])

        def observe_send(payload):
            saved = json.loads(self.journal.path.read_text())
            self.assertEqual(saved['daily_risk']['starting_capital'], 100_000)
            self.assertEqual(saved['daily_risk']['original_limit'], 5_000)
            self.assertEqual(saved['entry_claim'], 'entry-1')
            self.assertEqual(payload['quantity'], '130')
            return {'status': True, 'data': {'orderid': 'entry-order'}}

        self.sdk.side_effect = observe_send
        self.assertIs(self.submit().outcome, PlacementOutcome.ACKNOWLEDGED)
        self.sdk.assert_called_once()

    def test_live_bid_hits_exact_threshold_and_recovery_ack_does_not_clear_warning(self):
        self.risk.refresh(at=self.at, capital=self.cash('100689.20'))
        self.place_entry(filled=65, quantity=65)
        status = self.risk.refresh(at=self.at, capital=self.cash(80_000), mark=self.mark('123'))
        self.assertEqual(status['original_limit'], 5_034.46)
        self.assertEqual(status['assessed_pnl'], -5_034.46)
        self.assertEqual(status['remaining'], 0)
        self.assertTrue(status['warning'] and status['paused'])

        self.trader._recovery_needs_operator = True
        self.trader.request_recovery_acknowledgement()
        self.drain()
        self.assertFalse(self.trader._recovery_needs_operator)
        recovered = self.risk.refresh(at=self.at, capital=None, mark=self.mark('125'))
        self.assertGreater(recovered['remaining'], 0)
        self.assertTrue(recovered['warning'] and recovered['paused'])
        self.assertTrue(json.loads(self.journal.path.read_text())['daily_risk']['warning'])
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'protective-exit'}}
        self.assertIs(self.sell(65, 'protective-exit').outcome, PlacementOutcome.ACKNOWLEDGED)
        payload = self.sdk.call_args.args[0]
        self.assertEqual((payload['transactiontype'], payload['quantity']), ('SELL', '65'))
        self.assertTrue(self.trader.position_manager.daily_risk_status['paused'])

    def test_gui_allowance_partial_exit_and_restart_preserve_warning_and_exact_budget(self):
        from myQuant.gui.noCamel1 import UnifiedTradingGUI

        self.risk.refresh(at=self.at, capital=self.cash())
        self.place_entry()
        self.sdk.return_value = {'status': True, 'data': {'orderid': 'sell-1'}}
        at = self.at
        self.assertIs(self.sell(130).outcome, PlacementOutcome.ACKNOWLEDGED)
        tag = self.sdk.call_args.args[0]['ordertag']
        row = self.sell_row(tag, 'sell-1', at, filled=65)
        partial_fills = (
            dict(self.fill('sell-1', 'fill-a', 'SELL', 30, at), fillprice='132.95'),
            dict(self.fill('sell-1', 'fill-b', 'SELL', 35, at), fillprice='132.90'),
        )
        self.publish(net=65, orders=(self.entry_order, row), trades=(*self.entry_trades, *partial_fills))
        status = self.risk.refresh(at=self.at, capital=self.cash(80_000), mark=self.mark())
        self.assertEqual((status['realized_gross_pnl'], status['open_loss'], status['estimated_charges']),
                         (-4_360, 780, 75.50))
        self.assertEqual(status['assessed_pnl'], -5_215.51)
        self.assertTrue(status['warning'] and status['paused'])
        self.assertTrue(self.trader.position_manager.confirmed_accounting_pending)

        trader = self.trader
        trader._live_risk = self.risk
        trader.source.connection_generation = 1
        trader._live_bid = Mock()
        trader._live_bid.current.side_effect = lambda *_: self.mark()
        trader._live_capital_event = None  # Opening capital was already journaled.
        gui = SimpleNamespace(active_trader=trader, system_mode=Mock(),
                              _cloud_daily_risk={'initialized': True, 'warning': False},
                              _send_risk_command=Mock(), daily_risk_label=Mock(), live_daily_risk_label=Mock(),
                              after=Mock(), _refresh_daily_risk_display=Mock())
        gui.system_mode.get.return_value = 'CLOUD'
        gui._daily_risk_target = lambda: UnifiedTradingGUI._daily_risk_target(gui)
        gui._current_daily_risk = lambda: UnifiedTradingGUI._current_daily_risk(gui)

        trader._recovery_needs_operator = True
        reads = self.read.call_count
        with patch('myQuant.gui.noCamel1.messagebox.askyesno', return_value=True):
            UnifiedTradingGUI._acknowledge_daily_recovery(gui)
            self.drain()
            self.assertFalse(trader._recovery_needs_operator)
            self.assertEqual(gui._current_daily_risk()['authorized_limit'], 5_000)
            self.assertTrue(gui._current_daily_risk()['paused'])

            with patch('myQuant.gui.noCamel1.simpledialog.askfloat', return_value=1_000):
                UnifiedTradingGUI._authorize_daily_risk(gui)
            self.assertEqual(self.journal.state['daily_risk']['extensions'], [])
            self.drain()
        gui._send_risk_command.assert_not_called()
        self.assertEqual(self.read.call_count, reads)
        self.assertEqual(self.sdk.call_count, 1)  # Only the earlier simulated SELL.
        extended = gui._current_daily_risk()
        self.assertEqual((extended['authorized_limit'], extended['remaining']), (6_000, 784.49))
        self.assertTrue(extended['warning'])
        self.assertFalse(extended['paused'])
        UnifiedTradingGUI._refresh_daily_risk_display(gui)
        label = gui.live_daily_risk_label.configure.call_args.kwargs['text']
        for expected in ('WARNING RETAINED', 'Original 5,000.00', 'Authorized 6,000.00', 'Left 784.49'):
            self.assertIn(expected, label)

        day = status['trading_date']
        request_id = extended['extensions'][0]['request_id']
        trader.request_daily_allowance(1_000, request_id, day)
        self.drain()
        self.assertEqual(len(self.journal.state['daily_risk']['extensions']), 1)
        with self.assertLogs('myQuant.live.trader', 'WARNING') as logs:
            trader.request_daily_allowance(2_000, request_id, day)
            self.drain()
        self.assertIn('used with a different amount', '\n'.join(logs.output))
        self.assertEqual(gui._current_daily_risk()['authorized_limit'], 6_000)

        final_fill = dict(self.fill('sell-1', 'fill-c', 'SELL', 65, self.at), fillprice='188.00')
        trades = (*self.entry_trades, *partial_fills, final_fill)
        orders = (self.entry_order, dict(row, status='complete', filledshares='130'))
        self.publish(net=0, orders=orders, trades=trades)
        flat = self.risk.refresh(at=self.at, capital=self.cash(95_000))
        self.assertEqual((flat['realized_gross_pnl'], flat['open_loss'], flat['estimated_charges']),
                         (-5_140, 0, 98.97))
        self.assertEqual(flat['assessed_pnl'], -5_238.98)

        self.journal.close()
        self.journal = self.open_journal()
        self.trader.position_manager = PositionManager(
            validate_and_freeze_config(self.trader.config), self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        self.risk = LiveRisk(self.trader, self.contract)
        trader._live_risk = self.risk
        self.publish(net=0, orders=(), trades=())
        with self.assertLogs('myQuant.live.trader', 'WARNING') as logs:
            trader.request_daily_allowance(2_000, 'conflicting-broker-state', day)
            self.drain()
        self.assertIn('Daily allowance rejected', '\n'.join(logs.output))
        self.assertEqual(len(self.journal.state['daily_risk']['extensions']), 1)
        with self.assertRaises(JournalError):
            self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                   adverse_exit_price='188')
        missing = gui._current_daily_risk()
        self.assertFalse(missing['valuation_trusted'])
        self.assertTrue(missing['warning'])
        UnifiedTradingGUI._refresh_daily_risk_display(gui)
        label = gui.live_daily_risk_label.configure.call_args.kwargs['text']
        for expected in ('WARNING RETAINED', 'ENTRIES PAUSED', 'Left unavailable', missing['blocker']):
            self.assertIn(expected, label)
        self.publish(net=0, orders=orders, trades=(*trades, final_fill))
        recovered = self.risk.refresh(at=self.at, capital=self.cash(95_000))
        self.assertEqual((recovered['starting_capital'], recovered['remaining']), (100_000, 761.02))
        self.assertEqual(recovered['estimated_charges'], 98.97)
        self.assertTrue(recovered['warning'])
        self.assertEqual(len(self.trader.position_manager.confirmed_executions), 4)

        budget = self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                        adverse_exit_price='188')
        self.assertEqual((budget.remaining_daily_risk, budget.per_trade_risk), (Decimal('761.02'), 4_750))
        self.assertEqual(budget.risk_per_lot + budget.round_trip_charge_estimate, Decimal('856.52334548'))
        self.assertEqual(budget.max_quantity, 0)
        fits = self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                      adverse_exit_price='189.50')
        self.assertEqual(fits.max_quantity, 65)

        self.at += timedelta(seconds=float(trader.config['feed_health']['max_reconciliation_staleness_sec']) + 1)
        self.assertIsNone(trader.broker_account_view(self.at))
        reads = self.read.call_count
        self.sdk.reset_mock()
        with self.assertLogs('myQuant.live.trader', 'WARNING') as logs:
            trader.request_daily_allowance(2_000, 'stale-broker-state', day)
            self.drain()
        self.assertIn('Daily allowance rejected', '\n'.join(logs.output))
        self.assertEqual(self.read.call_count, reads)
        self.assertEqual(len(self.journal.state['daily_risk']['extensions']), 1)
        with self.assertRaises(JournalError):
            self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                   adverse_exit_price='189.50')
        self.sdk.assert_not_called()

    def test_stale_or_insufficient_bid_preserves_warning_and_blocks_valuation(self):
        self.risk.refresh(at=self.at, capital=self.cash())
        self.place_entry(filled=65, quantity=65)
        self.risk.refresh(at=self.at, capital=None, mark=self.mark('100'))
        old = self.at - timedelta(minutes=5)
        for quote in (None, replace(self.mark(), as_of=old), self.mark(quantity=64),
                      replace(self.mark(), token='different'), self.mark('100.012')):
            with self.subTest(quote=quote):
                status = self.risk.refresh(at=self.at, capital=None, mark=quote)
                self.assertFalse(status['valuation_trusted'])
                self.assertIsNone(status['remaining'])
                self.assertTrue(status['warning'] and status['paused'])
        with self.assertRaisesRegex(JournalError, 'current broker bid'):
            self.risk.authorize_allowance(1000, 'unvalued', status['trading_date'], at=self.at)
        self.assertEqual(self.journal.state['daily_risk']['extensions'], [])

    def test_funding_and_reconciliation_fail_closed(self):
        stale = CapitalObservation(100_000, self.at - timedelta(minutes=5))
        for capital in (None, stale, self.cash(0)):
            status = self.risk.refresh(at=self.at, capital=capital)
            self.assertFalse(status['valuation_trusted'])
            self.assertIsNone(self.journal.state['daily_risk'])
        self.risk.refresh(at=self.at, capital=self.cash())
        with self.assertRaisesRegex(ValueError, 'Current broker available cash'):
            self.risk.entry_budget(at=self.at, capital=stale, entry_price='200', adverse_exit_price='188')
        self.place_entry(filled=65, quantity=65)
        self.publish(net=65, orders=(self.entry_order,), trades=())
        status = self.risk.refresh(at=self.at, capital=self.cash(), mark=self.mark())
        self.assertFalse(status['valuation_trusted'])
        self.assertIn('reconciliation', status['blocker'])

    def test_current_cash_limits_per_trade_separately_from_opening_cash(self):
        self.risk.refresh(at=self.at, capital=self.cash())
        budget = self.risk.entry_budget(at=self.at, capital=self.cash(80_000), entry_price='200',
                                        adverse_exit_price='165')
        self.assertEqual((budget.remaining_daily_risk, budget.per_trade_risk), (5_000, 4_000))
        self.assertEqual(budget.max_quantity, 65)
        with self.assertRaisesRegex(JournalError, 'exceeds the live risk or funding budget'):
            self.risk.submit_entry(
                self.adapter, request(account_id='CLIENT', created_at=self.at), at=self.at,
                capital=self.cash(80_000), adverse_exit_price='165', request_refresh=self.queue_refresh,
            )
        self.sdk.assert_not_called()

    def test_turnover_costs_can_reduce_the_buy_before_journaling(self):
        self.risk.refresh(at=self.at, capital=self.cash())
        # At 5% of 32,800, two lots fit a 1,560 move plus the old flat 60.
        # Actual premium-based estimates put that order over 1,640.
        budget = self.risk.entry_budget(at=self.at, capital=self.cash(32_800),
                                        entry_price='200', adverse_exit_price='188')
        self.assertEqual((budget.max_quantity, budget.per_trade_risk), (65, 1640))
        self.assertEqual(budget.round_trip_charge_estimate, Decimal('76.52334548'))
        with self.assertRaisesRegex(JournalError, 'exceeds the live risk or funding budget'):
            self.risk.submit_entry(
                self.adapter, request(account_id='CLIENT', created_at=self.at), at=self.at,
                capital=self.cash(32_800), adverse_exit_price='188', request_refresh=self.queue_refresh,
            )
        self.assertIsNone(self.journal.state['entry_claim'])
        self.sdk.assert_not_called()

    def test_unrealized_gain_does_not_add_risk_headroom(self):
        self.risk.refresh(at=self.at, capital=self.cash())
        pre_entry_mark = replace(self.mark('260'), as_of=self.at - timedelta(seconds=1))
        self.place_entry(filled=65, quantity=65)
        stale = self.risk.refresh(at=self.at, capital=None, mark=pre_entry_mark)
        self.assertIn('predates the confirmed BUY', stale['blocker'])
        status = self.risk.refresh(at=self.at, capital=None, mark=self.mark('260'))
        self.assertEqual(status['open_loss'], 0)
        self.assertEqual(status['remaining'], 4_970.54)

    def test_missing_original_capital_after_execution_cannot_be_recreated(self):
        self.place_entry(filled=65, quantity=65)
        status = self.risk.refresh(at=self.at, capital=self.cash(80_000), mark=self.mark())
        self.assertFalse(status['valuation_trusted'])
        self.assertIn('original daily capital is missing', status['blocker'])
        self.assertIsNone(self.journal.state['daily_risk'])

    def test_journal_write_failure_cannot_bypass_risk_before_sdk_send(self):
        with patch('myQuant.live.execution_journal.os.replace', side_effect=OSError('injected')):
            with self.assertRaisesRegex(JournalError, 'Journal write failed'):
                self.submit()
        self.sdk.assert_not_called()
        self.assertIsNone(self.journal.state['entry_claim'])
        self.assertIsNotNone(self.journal.fault)

    def test_locked_executor_and_paper_risk_inputs_cannot_initialize_live_capital(self):
        with self.assertRaisesRegex(RuntimeError, 'execution remains intentionally locked'):
            BrokerExecutorNotEnabled().preflight()
        self.trader._refresh_daily_risk(self.at, trusted=True)
        self.assertIsNone(self.journal.state['daily_risk'])
