from copy import deepcopy
import unittest

from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config
from myQuant.utils.trading_scope import trading_scope_errors


class TradingScopeTests(unittest.TestCase):
    def setUp(self):
        self.config = create_config_from_defaults(RunProfile.FILE_PAPER)

    def test_default_scope_and_existing_risk_policy_are_preserved(self):
        frozen = validate_and_freeze_config(self.config)
        self.assertEqual(frozen['broker_policy']['broker'], 'ANGEL_ONE')
        self.assertEqual(frozen['risk']['tp_points'], (2., 5.))
        self.assertEqual(frozen['risk']['daily_loss_limit_percent'], 5.)

    def test_wrong_scope_is_rejected_at_the_normal_validation_boundary(self):
        for section, field, value in [('broker_policy', 'broker', 'ZERODHA'),
                                      ('instrument', 'exchange', 'NSE'),
                                      ('instrument', 'instrument_type', 'NIFTYFUT'),
                                      ('instrument', 'product_type', 'CARRYFORWARD'),
                                      ('session', 'is_intraday', False),
                                      ('broker_policy', 'validity', 'IOC')]:
            with self.subTest(section=section, field=field, value=value):
                config = deepcopy(self.config)
                config[section][field] = value
                with self.assertRaises(ValueError):
                    validate_and_freeze_config(config)

    def test_file_paper_accepts_local_labels(self) -> None:
        for symbol in ('DataFile', '2011P'):
            with self.subTest(symbol=symbol):
                self.config['instrument']['symbol'] = symbol
                frozen = validate_and_freeze_config(self.config)
                self.assertEqual(frozen['instrument']['symbol'], symbol)

    def test_stream_profiles_reject_out_of_scope_symbols(self) -> None:
        for profile in (RunProfile.STREAM_PAPER, RunProfile.STREAM_LIVE):
            for symbol in ('DataFile', 'BANKNIFTY', 'NIFTYNXT50', 'NIFTY26NOV26FUT'):
                with self.subTest(profile=profile, symbol=symbol):
                    config = create_config_from_defaults(profile)
                    config['instrument']['symbol'] = symbol
                    with self.assertRaisesRegex(ValueError, 'instrument.symbol must identify NIFTY options'):
                        validate_and_freeze_config(config)

    def test_ce_and_pe_contract_names_are_in_scope(self):
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        for symbol in ['NIFTY10NOV2624000CE', 'NIFTY10NOV2624000PE']:
            config['instrument']['symbol'] = symbol
            self.assertEqual(trading_scope_errors(config), [])

    def test_published_write_limits_cannot_be_increased_or_disabled(self):
        for field, values in [('per_second', [10, 0, True]), ('per_minute', [501, -1]),
                              ('per_hour', [1001, 1.5])]:
            for value in values:
                with self.subTest(field=field, value=value):
                    config = deepcopy(self.config)
                    config['broker_policy']['write_limits'][field] = value
                    self.assertTrue(trading_scope_errors(config))

    def test_lower_request_budgets_are_allowed(self):
        self.config['broker_policy']['write_limits']['per_second'] = 2
        self.assertEqual(trading_scope_errors(self.config), [])

    def test_live_requires_a_real_option_selection(self):
        config = create_config_from_defaults(RunProfile.STREAM_LIVE)
        self.assertTrue(any('selected NIFTY' in error for error in trading_scope_errors(config)))
