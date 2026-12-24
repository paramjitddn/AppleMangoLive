import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import queue
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from myQuant.core.daily_risk import DailyRisk
from myQuant.core.position_manager import PositionManager
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.live.trader import LiveTrader, OperatorEngineEvent
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, freeze_config, validate_and_freeze_config
from myQuant.utils.clock import configure_market_timezone, trading_date


AT = datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc)


def manager() -> PositionManager:
    config = create_config_from_defaults(RunProfile.FILE_PAPER)
    frozen = validate_and_freeze_config(config)
    return PositionManager(frozen, DummyCapital(frozen))


def stream_paper_manager(path: Path, **risk_settings) -> PositionManager:
    config = create_config_from_defaults(RunProfile.STREAM_PAPER)
    config['risk'].update(risk_settings)
    frozen = freeze_config(config)
    pm = PositionManager(frozen, DummyCapital(frozen), contract_lot_size=65)
    pm._get_checkpoint_path = lambda: path
    return pm


class DailyRiskWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        configure_market_timezone('Asia/Kolkata')

    def test_paper_runtime_limit_keeps_existing_position_checkpoint_compatible(self) -> None:
        config = create_config_from_defaults(RunProfile.STREAM_PAPER)
        config.pop("paper_one_hour_limit")
        original = freeze_config(config)
        pm = PositionManager(original, DummyCapital(original), contract_lot_size=65)
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                config["paper_one_hour_limit"] = enabled
                frozen = freeze_config(config)
                current = PositionManager(frozen, DummyCapital(frozen), contract_lot_size=65)
                self.assertEqual(current.config_hash, pm.config_hash)

    def test_percentage_validation_rejects_missing_zero_nan_and_bool(self) -> None:
        for value in (0, -1, float('nan'), float('inf'), True, 101):
            config = create_config_from_defaults(RunProfile.FILE_PAPER)
            config['risk']['daily_loss_limit_percent'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_and_freeze_config(config)

    def test_baseline_applies_both_five_percent_caps_and_base_stop(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['risk']['risk_per_trade_percent'] = 5.0  # Historical 5% baseline.
        self.assertEqual(config['risk']['risk_per_trade_percent'], 5.0)
        self.assertEqual(config['risk']['daily_loss_limit_percent'], 5.0)
        config['risk']['first_trade_lots'] = 10
        frozen = validate_and_freeze_config(config)
        pm = PositionManager(frozen, DummyCapital(frozen))
        pid = pm.open_position('NIFTY', 200., AT, AT, lots_override=10)
        self.assertIsNotNone(pid)
        position = pm.positions[pid]
        self.assertEqual(position.initial_quantity, 390)
        self.assertEqual(position.stop_loss_price, 188.)
        self.assertEqual(pm.daily_risk_status['original_limit'], 5_000.)

    def test_per_trade_cap_limits_sizing_when_current_capital_is_lower(self) -> None:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['risk']['risk_per_trade_percent'] = 5.0
        config['risk']['first_trade_lots'] = 10
        frozen = validate_and_freeze_config(config)
        capital = DummyCapital(frozen)
        pm = PositionManager(frozen, capital)
        pm.refresh_daily_risk(AT)
        # At 60,000 available, the per-trade budget is 3,000 and the
        # day-start allowance is still 5,000. Each lot risks 65 * 12.
        capital._dummy_capital = 60_000.0
        pid = pm.open_position('NIFTY', 100., AT, AT, lots_override=10)
        self.assertIsNotNone(pid)
        self.assertEqual(pm.positions[pid].initial_quantity, 195)
        self.assertEqual(pm.daily_risk_status['original_limit'], 5_000.)

    def test_one_position_including_partial_exit_blocks_direct_entry(self) -> None:
        pm = manager()
        pid = pm.open_position('NIFTY', 200., AT, AT)
        self.assertIsNotNone(pid)
        pm.close_position_partial(pid, 201., 65, AT, 'partial', AT)
        self.assertEqual(pm.positions[pid].current_quantity, 65)
        self.assertIsNone(pm.open_position('NIFTY', 200., AT, AT))
        self.assertEqual(len(pm.positions), 1)

    def test_override_is_capped_by_remaining_day_budget(self) -> None:
        pm = manager()
        pid = pm.open_position('NIFTY', 200., AT, AT)
        pm.close_position_full(pid, 169., AT, 'loss', AT)
        remaining = pm.daily_risk.remaining
        self.assertGreater(remaining, 856.52)  # One lot including both orders.
        self.assertLess(remaining, 1560)
        pid = pm.open_position('NIFTY', 200., AT, AT, lots_override=6)
        self.assertIsNotNone(pid)
        self.assertEqual(pm.positions[pid].initial_quantity, 65)

    def test_less_than_one_lot_pauses_until_user_extends(self) -> None:
        pm = manager()
        pid = pm.open_position('NIFTY', 200., AT, AT)
        pm.close_position_full(pid, 165., AT, 'loss', AT)
        self.assertIsNone(pm.open_position('NIFTY', 200., AT, AT))
        self.assertTrue(pm.daily_risk_status['paused'])
        pm.authorize_daily_allowance(1000, 'operator-1', trading_date(AT).isoformat(), AT)
        self.assertFalse(pm.daily_risk_status['paused'])
        self.assertTrue(pm.daily_risk_status['warning'])
        self.assertIsNotNone(pm.open_position('NIFTY', 200., AT, AT))

    def test_open_loss_pauses_without_liquidation_and_latches_on_recovery(self) -> None:
        pm = manager()
        pid = pm.open_position('NIFTY', 200., AT, AT)
        pm.refresh_daily_risk(AT, 150., True)
        self.assertTrue(pm.daily_risk_status['paused'])
        self.assertIn(pid, pm.positions)
        pm.refresh_daily_risk(AT, 200., True)
        self.assertTrue(pm.daily_risk_status['paused'])
        pm.authorize_daily_allowance(500, 'operator-1', trading_date(AT).isoformat(), AT)
        self.assertFalse(pm.daily_risk_status['paused'])
        self.assertIn(pid, pm.positions)

    def test_restart_restores_warning_capital_and_idempotent_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            pm = manager()
            pm.config = {**pm.config, 'run_profile': 'STREAM_PAPER'}
            pm._get_checkpoint_path = lambda: path
            pid = pm.open_position('NIFTY', 200., AT, AT)
            pm.close_position_full(pid, 150., AT, 'loss', AT)
            pm.authorize_daily_allowance(3000, 'same-request', trading_date(AT).isoformat(), AT)
            expected = pm.daily_risk_status
            reader = manager()
            reader.config = {**reader.config, 'run_profile': 'STREAM_PAPER'}
            reader._get_checkpoint_path = lambda: path
            reader.capital_provider._dummy_capital = 90000
            outcome = reader.initialize_recovery(AT)
            self.assertFalse(outcome.needs_operator)
            reader.refresh_daily_risk(AT)
            self.assertEqual(reader.daily_risk_status['starting_capital'], 100000)
            self.assertEqual(reader.daily_risk_status['authorized_limit'], expected['authorized_limit'])
            self.assertTrue(reader.daily_risk_status['warning'])
            reader.authorize_daily_allowance(3000, 'same-request', trading_date(AT).isoformat(), AT)
            self.assertEqual(len(reader.daily_risk.state['extensions']), 1)
            with self.assertRaises(ValueError):
                reader.authorize_daily_allowance(3001, 'same-request', trading_date(AT).isoformat(), AT)

    def test_flat_paper_restart_with_trailing_off_preserves_same_day_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            writer = stream_paper_manager(path, use_trail_stop=True)
            position_id = writer.open_position('NIFTY', 200., AT, AT)
            self.assertIsNotNone(position_id)
            writer.close_position_full(position_id, 150., AT, 'loss', AT)
            writer.authorize_daily_allowance(3000, 'morning-allowance', trading_date(AT).isoformat(), AT)
            saved = path.read_bytes()

            reader = stream_paper_manager(
                path, use_trail_stop=False, trail_activation_points=0., trail_distance_points=0.,
            )
            self.assertNotEqual(reader.config_hash, writer.config_hash)
            outcome = reader.initialize_recovery(AT + timedelta(hours=3))
            self.assertFalse(outcome.needs_operator)
            self.assertFalse(reader.use_trailing_stop)
            self.assertFalse(reader.positions)
            self.assertEqual(reader.completed_trades[0].trade_id, writer.completed_trades[0].trade_id)
            self.assertEqual(reader.daily_realized_pnl(AT), writer.daily_realized_pnl(AT))
            reader.refresh_daily_risk(AT + timedelta(hours=3))
            self.assertEqual(reader.daily_risk_status, writer.daily_risk_status)
            self.assertTrue(reader.daily_risk_status['warning'])
            self.assertEqual(path.read_bytes(), saved)

            changed_limit = stream_paper_manager(path, use_trail_stop=False, daily_loss_limit_percent=4.)
            self.assertTrue(changed_limit.initialize_recovery(AT).needs_operator)
            self.assertTrue(changed_limit.risk_recovery_blocked)
            self.assertIsNone(changed_limit.daily_risk.state)
            self.assertEqual(path.read_bytes(), saved)

    def test_open_paper_checkpoint_still_requires_original_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            writer = stream_paper_manager(path, use_trail_stop=True)
            self.assertIsNotNone(writer.open_position('NIFTY', 200., AT, AT))
            saved = path.read_bytes()

            reader = stream_paper_manager(path, use_trail_stop=False)
            outcome = reader.initialize_recovery(AT)
            self.assertEqual(outcome.reason, 'CHECKPOINT_CONFIG_HASH_MISMATCH')
            self.assertTrue(reader.risk_recovery_blocked)
            self.assertFalse(reader.positions)
            self.assertEqual(path.read_bytes(), saved)

    def test_untrusted_price_retains_last_loss_and_reports_uncertainty(self) -> None:
        pm = manager()
        pm.open_position('NIFTY', 200., AT, AT)
        pm.refresh_daily_risk(AT, 190., True)
        previous = pm.daily_risk_status['assessed_pnl']
        pm.refresh_daily_risk(AT, 300., False)
        self.assertEqual(pm.daily_risk_status['assessed_pnl'], previous)
        self.assertFalse(pm.daily_risk_status['valuation_trusted'])

    def test_invalid_checkpoint_cannot_be_acknowledged_into_fresh_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'checkpoint.json'
            path.write_text('{broken')
            pm = manager()
            pm.config = {**pm.config, 'run_profile': 'STREAM_PAPER'}
            pm._get_checkpoint_path = lambda: path
            self.assertTrue(pm.initialize_recovery(AT).needs_operator)
            self.assertTrue(pm.refresh_daily_risk(AT)['paused'])
            self.assertIsNone(pm.open_position('NIFTY', 200., AT, AT))
            self.assertEqual(path.read_text(), '{broken')

    def test_new_trading_date_resets_budget_but_stale_authorization_is_rejected(self) -> None:
        risk = DailyRisk(5)
        risk.start(trading_date(AT), 100000)
        risk.assess(-6000, 0, True)
        tomorrow = AT + timedelta(days=1)
        risk.start(trading_date(tomorrow), 90000)
        self.assertEqual(risk.limit, 4500)
        self.assertFalse(risk.state['warning'])
        with self.assertRaises(ValueError):
            risk.extend(1000, 'old-day', trading_date(AT).isoformat(), tomorrow)

    def test_recovery_ack_does_not_clear_daily_halt(self) -> None:
        trader = LiveTrader.__new__(LiveTrader)
        trader.position_manager = manager()
        trader.position_manager.refresh_daily_risk(AT)
        trader.position_manager.daily_risk.assess(-5000, 0, True)
        trader._recovery_needs_operator = True
        trader.strategy = SimpleNamespace(acknowledge_recovery=Mock())
        trader._process_operator_event(OperatorEngineEvent('ACKNOWLEDGE_RECOVERY', 'reviewed'))
        self.assertFalse(trader._recovery_needs_operator)
        self.assertTrue(trader.position_manager.daily_risk.state['paused'])

    def test_allowance_validation_and_replay_do_not_silently_grant_unlimited_risk(self) -> None:
        risk = DailyRisk(5)
        risk.start(trading_date(AT), 100000)
        risk.assess(-5200, 0, True)
        for amount in (True, 0, -1, float('nan'), float('inf')):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                risk.extend(amount, 'x', trading_date(AT).isoformat(), AT)
        risk.extend(100, 'small', trading_date(AT).isoformat(), AT)
        self.assertTrue(risk.state['paused'])
        risk.extend(1500, 'enough', trading_date(AT).isoformat(), AT)
        self.assertFalse(risk.state['paused'])
        self.assertEqual(risk.remaining, 1400)
        self.assertTrue(risk.state['warning'])

    def test_cloud_authorization_is_queued_and_ack_does_not_grant_allowance(self) -> None:
        from myQuant import main
        pm = manager()
        pm.refresh_daily_risk(AT)
        pm.daily_risk.assess(-5000, 0, True)
        pm.daily_risk_status = pm.daily_risk.snapshot()
        trader = SimpleNamespace(position_manager=pm, request_daily_allowance=Mock(),
                                 request_recovery_acknowledgement=Mock())
        fake_state = SimpleNamespace(lock=threading.Lock(), is_running=True,
                                     runner=SimpleNamespace(trader=trader))
        with patch.object(main, 'state', fake_state):
            result = asyncio.run(main.authorize_daily_allowance({
                'amount': 1000, 'request_id': 'ui-request',
                'trading_date': trading_date(AT).isoformat(),
            }))
            self.assertEqual(result['status'], 'queued')
            trader.request_daily_allowance.assert_called_once_with(1000, 'ui-request', trading_date(AT).isoformat())
            asyncio.run(main.acknowledge_recovery())
            self.assertEqual(pm.daily_risk.limit, 5000)
            self.assertTrue(pm.daily_risk.state['paused'])
            with self.assertRaises(main.HTTPException):
                asyncio.run(main.authorize_daily_allowance({'amount': float('inf'),
                    'request_id': 'bad', 'trading_date': trading_date(AT).isoformat()}))

    def test_gui_submits_only_explicit_amount_and_retains_warning_display(self) -> None:
        from myQuant.gui.noCamel1 import UnifiedTradingGUI
        pm = manager()
        pm.refresh_daily_risk(AT)
        pm.daily_risk.assess(-5200, 0, True)
        pm.daily_risk_status = pm.daily_risk.snapshot()
        trader = SimpleNamespace(position_manager=pm, is_running=True, request_daily_allowance=Mock())
        gui = SimpleNamespace(active_trader=trader, system_mode=SimpleNamespace(get=lambda: 'LOCAL'),
                              daily_risk_label=Mock(), after=Mock(), _refresh_daily_risk_display=Mock())
        gui._daily_risk_target = lambda: UnifiedTradingGUI._daily_risk_target(gui)
        gui._current_daily_risk = lambda: UnifiedTradingGUI._current_daily_risk(gui)
        with patch('myQuant.gui.noCamel1.simpledialog.askfloat', return_value=1500), \
             patch('myQuant.gui.noCamel1.messagebox.askyesno', return_value=True):
            UnifiedTradingGUI._authorize_daily_risk(gui)
        args = trader.request_daily_allowance.call_args.args
        self.assertEqual(args[0], 1500)
        self.assertEqual(args[2], trading_date(AT).isoformat())
        self.assertTrue(args[1])
        UnifiedTradingGUI._refresh_daily_risk_display(gui)
        self.assertIn('WARNING RETAINED', gui.daily_risk_label.configure.call_args.kwargs['text'])

    def test_export_includes_daily_risk_state(self) -> None:
        from myQuant.live.forward_test_results import ForwardTestResults
        pm = manager()
        pm.refresh_daily_risk(AT)
        exporter = ForwardTestResults(pm.config, pm, AT)
        rows = exporter.get_config_table().to_dict("records")
        self.assertTrue(any('Daily Risk Status' in str(row) and 'starting_capital' in str(row) for row in rows))

    def test_paper_and_live_tabs_build_the_same_risk_controls(self) -> None:
        from myQuant.gui.noCamel1 import UnifiedTradingGUI
        gui = SimpleNamespace(tab_paper=object(), _build_symbol_management_frame=Mock(),
            _build_simulation_controls_frame=Mock(), start_cloud_paper=Mock(),
            _on_paper_exit=Mock(), _on_paper_start=Mock(), download_cloud_reports=Mock(),
            _authorize_daily_risk=Mock(), _acknowledge_daily_recovery=Mock(),
            _refresh_daily_risk_display=Mock(), after=Mock())
        gui._build_daily_risk_controls = lambda parent: UnifiedTradingGUI._build_daily_risk_controls(gui, parent)
        gui.tab_live = object()
        gui._toggle_live_button = Mock()
        gui._on_live_exit = Mock()
        with patch('myQuant.gui.noCamel1.ttk') as ttk, patch('myQuant.gui.noCamel1.tk.BooleanVar'):
            for build_tab in (UnifiedTradingGUI._build_paper_tab, UnifiedTradingGUI._build_live_tab):
                ttk.reset_mock()
                build_tab(gui)
                actions = {call.kwargs.get('text'): call.kwargs.get('command') for call in ttk.Button.call_args_list}
                self.assertIs(actions['Authorize Additional Allowance'], gui._authorize_daily_risk)
                self.assertIs(actions['Acknowledge Recovery'], gui._acknowledge_daily_recovery)
        gui.after.assert_called_once_with(500, gui._refresh_daily_risk_display)

    def test_cloud_start_override_and_stopped_local_warning_remain_visible(self) -> None:
        from myQuant.gui.noCamel1 import UnifiedTradingGUI
        gui = SimpleNamespace(system_mode=SimpleNamespace(get=lambda: 'LOCAL'),
            cloud_paper_active=True, _cloud_daily_risk={'initialized': True, 'warning': True},
            active_trader=None)
        gui._daily_risk_target = lambda: UnifiedTradingGUI._daily_risk_target(gui)
        risk = UnifiedTradingGUI._current_daily_risk(gui)
        self.assertTrue(risk['warning'])
        gui.cloud_paper_active = False
        self.assertTrue(UnifiedTradingGUI._current_daily_risk(gui)['warning'])
