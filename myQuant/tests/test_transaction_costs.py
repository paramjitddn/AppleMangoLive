"""Independent Angel One NSE premium examples, including fees at the lot boundary."""
from decimal import Decimal
import unittest

from myQuant.core.position_manager import PositionManager, compute_number_of_lots
from myQuant.core.transaction_costs import CHARGE_KEYS, decimal_rates, order_costs, round_trip_cost
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.tests.test_daily_risk_workflow import AT
from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.config_helper import ConfigAccessor, RunProfile, create_config_from_defaults, validate_and_freeze_config


class TransactionCostsTests(unittest.TestCase):
    def setUp(self):
        configure_market_timezone('Asia/Kolkata')
        self.cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
        self.frozen = validate_and_freeze_config(self.cfg)
        self.rates = decimal_rates(self.frozen['risk'])

    def test_nse_option_premium_per_lakh(self):
        for buy in (True, False):
            with self.subTest(buy=buy):
                item = order_costs(Decimal(100000), self.rates, is_buy=buy)
                self.assertEqual(item['commission'], 20)
                self.assertEqual(item['exchange_charges'], Decimal('35.5299'))
                self.assertEqual(item['ipft'], Decimal('0.0001'))
                self.assertEqual(item['sebi_charges'], Decimal('0.10'))
                self.assertEqual(item['gst'], Decimal('10.0134'))
                self.assertEqual(item['stamp_duty'], 3 if buy else 0)
                self.assertEqual(item['stt'], 0 if buy else 150)
                self.assertEqual(item['total_costs'], Decimal('68.6434' if buy else '215.6434'))
                self.assertEqual(order_costs(Decimal(0), self.rates, is_buy=buy)['total_costs'], 0)

    def test_frozen_overrides_and_incomplete_or_invalid_schedules(self):
        self.cfg['risk']['stt_percent'] = 0.10
        historical = validate_and_freeze_config(self.cfg)
        self.cfg['risk']['stt_percent'] = 0.25
        self.assertEqual(order_costs(100000., historical['risk'], is_buy=False)['stt'], 100.)
        self.assertEqual(order_costs(100000., self.frozen['risk'], is_buy=False)['stt'], 150.)
        for key in CHARGE_KEYS:
            cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
            del cfg['risk'][key]
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, key):
                validate_and_freeze_config(cfg)
        for value in (True, -1, float('inf'), float('nan'), 101):
            self.cfg['risk']['stt_percent'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'stt_percent'):
                validate_and_freeze_config(self.cfg)

    def test_stop_loss_plus_costs_gate_per_trade_daily_and_cash(self):
        # Six lots have a price loss of 4,680 plus 223.14 of charges.
        self.assertEqual(round_trip_cost(390, Decimal(200), Decimal(188), self.rates),
                         Decimal('223.14007288'))
        self.cfg['risk']['risk_per_trade_percent'] = 5.0
        accessor = ConfigAccessor(validate_and_freeze_config(self.cfg))
        self.assertEqual(compute_number_of_lots(accessor, 100000, 200, 188), 6)
        self.assertEqual(compute_number_of_lots(accessor, 96000, 200, 188), 5)
        self.assertEqual(compute_number_of_lots(accessor, 100000, 200, 187), 5)
        self.cfg['risk']['risk_per_trade_percent'] = 0
        self.assertEqual(compute_number_of_lots(ConfigAccessor(self.cfg), 13050, 200, 188), 0)
        self.assertEqual(compute_number_of_lots(ConfigAccessor(self.cfg), 13077, 200, 188), 1)
        pm = PositionManager(self.frozen, DummyCapital(self.frozen))
        pid = pm.open_position('NIFTY', 200., AT, AT)
        pm.close_position_full(pid, 168.50, AT, 'loss', AT)
        self.assertTrue(780 < pm.daily_risk.remaining < 856.52)
        self.assertIsNone(pm.open_position('NIFTY', 200., AT, AT, lots_override=1))
        self.assertTrue(pm.daily_risk_status['paused'])

    def test_split_exits_get_separate_brokerage_and_one_buy_fee(self):
        self.cfg['risk']['first_trade_lots'] = 5
        frozen = validate_and_freeze_config(self.cfg)
        pm = PositionManager(frozen, DummyCapital(frozen))
        pid = pm.open_position('NIFTY', 267.75, AT, AT, lots_override=5)
        pm.close_position_partial(pid, 270., 130, AT, 'TP1', AT)
        # Risk includes the entire incurred BUY fee even while some is unallocated.
        partial_cost = (40 + (87018.75 + 35100) * .0003563) * 1.18 + 35100 * .0015 + 87018.75 * .00003
        self.assertAlmostEqual(pm.daily_risk_status['assessed_pnl'], 292.50 - partial_cost)
        self.assertAlmostEqual(pm.refresh_daily_risk(AT, 267.75, True)['assessed_pnl'], 292.50 - partial_cost)
        pm.close_position_full(pid, 266.65, AT, 'SL', AT)
        self.assertAlmostEqual(sum(t.commission for t in pm.completed_trades), 277.259763627)
        self.assertAlmostEqual(pm.daily_realized_pnl(AT), -199.259763627)
        self.assertAlmostEqual(pm.daily_risk_status['assessed_pnl'], pm.daily_realized_pnl(AT))
