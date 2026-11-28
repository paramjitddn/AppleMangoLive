"""Offline live risk tests using accepted broker snapshots and a mock SDK."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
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
        self.risk.refresh(at=self.at, capital=self.cash(100_700))
        self.place_entry(filled=65, quantity=65)
        status = self.risk.refresh(at=self.at, capital=self.cash(80_000), mark=self.mark('123'))
        self.assertEqual(status['original_limit'], 5_035)
        self.assertEqual(status['assessed_pnl'], -5_035)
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

    def test_partial_exit_restart_exact_budget_and_estimate_once_per_order(self):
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
                         (-4_360, 780, 60))
        self.assertEqual(status['assessed_pnl'], -5_200)
        self.assertTrue(status['warning'] and status['paused'])
        self.assertTrue(self.trader.position_manager.confirmed_accounting_pending)

        day = status['trading_date']
        extended = self.risk.authorize_allowance(1_000, 'operator-1', day, at=self.at, mark=self.mark())
        self.assertEqual((extended['authorized_limit'], extended['remaining']), (6_000, 800))
        self.assertTrue(extended['warning'])
        self.assertFalse(extended['paused'])
        repeated = self.risk.authorize_allowance(1_000, 'operator-1', day, at=self.at, mark=self.mark())
        self.assertEqual(len(repeated['extensions']), 1)

        final_fill = dict(self.fill('sell-1', 'fill-c', 'SELL', 65, self.at), fillprice='188.00')
        trades = (*self.entry_trades, *partial_fills, final_fill)
        orders = (self.entry_order, dict(row, status='complete', filledshares='130'))
        self.publish(net=0, orders=orders, trades=trades)
        flat = self.risk.refresh(at=self.at, capital=self.cash(95_000))
        self.assertEqual((flat['realized_gross_pnl'], flat['open_loss'], flat['estimated_charges']),
                         (-5_140, 0, 60))
        self.assertEqual(flat['assessed_pnl'], -5_200)

        self.journal.close()
        self.journal = self.open_journal()
        self.trader.position_manager = PositionManager(
            validate_and_freeze_config(self.trader.config), self.trader.capital, contract_lot_size=65)
        self.trader.position_manager._save_checkpoint = Mock()
        self.risk = LiveRisk(self.trader, self.contract)
        self.publish(net=0, orders=(), trades=())
        missing = self.risk.refresh(at=self.at, capital=self.cash(95_000))
        self.assertFalse(missing['valuation_trusted'])
        self.assertTrue(missing['warning'])
        self.publish(net=0, orders=orders, trades=(*trades, final_fill))
        recovered = self.risk.refresh(at=self.at, capital=self.cash(95_000))
        self.assertEqual((recovered['starting_capital'], recovered['remaining']), (100_000, 800))
        self.assertEqual(recovered['estimated_charges'], 60)
        self.assertTrue(recovered['warning'])
        self.assertEqual(len(self.trader.position_manager.confirmed_executions), 4)

        budget = self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                        adverse_exit_price='188')
        self.assertEqual((budget.remaining_daily_risk, budget.per_trade_risk), (800, 4_750))
        self.assertEqual(budget.risk_per_lot + budget.round_trip_charge_estimate, 840)
        self.assertEqual(budget.max_quantity, 0)
        fits = self.risk.entry_budget(at=self.at, capital=self.cash(95_000), entry_price='200',
                                      adverse_exit_price='188.65')
        self.assertEqual(fits.max_quantity, 65)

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

    def test_unrealized_gain_does_not_add_risk_headroom(self):
        self.risk.refresh(at=self.at, capital=self.cash())
        pre_entry_mark = replace(self.mark('260'), as_of=self.at - timedelta(seconds=1))
        self.place_entry(filled=65, quantity=65)
        stale = self.risk.refresh(at=self.at, capital=None, mark=pre_entry_mark)
        self.assertIn('predates the confirmed BUY', stale['blocker'])
        status = self.risk.refresh(at=self.at, capital=None, mark=self.mark('260'))
        self.assertEqual(status['open_loss'], 0)
        self.assertEqual(status['remaining'], 4_970)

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
