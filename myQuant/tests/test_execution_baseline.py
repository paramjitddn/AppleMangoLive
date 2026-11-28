"""Deterministic premium-tick replay of the existing paper exit semantics."""
from datetime import datetime, timedelta, timezone
import unittest

from myQuant.core.position_manager import PositionManager
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config


class ExistingPaperBaselineTests(unittest.TestCase):
    def manager(self):
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        config['risk']['first_trade_lots'] = 4
        frozen = validate_and_freeze_config(config)
        return PositionManager(frozen, DummyCapital(frozen))

    def replay(self, lots, prices):
        manager = self.manager()
        start = datetime(2026, 11, 3, 5, 0, tzinfo=timezone.utc)
        position_id = manager.open_position('NIFTY', 200, start, start, lots_override=lots)
        states = []
        for offset, price in enumerate(prices, 1):
            at = start + timedelta(seconds=offset)
            manager.process_price_exits({'close': price}, at, at)
            position = manager.positions.get(position_id)
            states.append(None if position is None else
                          (position.current_quantity, position.stop_loss_price, tuple(position.tp_executed)))
        return manager, states

    def test_two_lots_tp1_then_tp2(self):
        manager, states = self.replay(2, [201, 202, 205])
        self.assertEqual(states, [(130, 188., (False, False)), (65, 200., (True, False)), None])
        self.assertEqual([(t.exit_reason, t.quantity, t.exit_price) for t in manager.completed_trades],
                         [('Take Profit 1', 65, 202.), ('Take Profit 2', 65, 205.)])
        self.assertAlmostEqual(sum(t.gross_pnl for t in manager.completed_trades), 455.)
        self.assertAlmostEqual(sum(t.net_pnl for t in manager.completed_trades),
                               455. - sum(t.commission for t in manager.completed_trades))

    def test_one_lot_finishes_at_tp1(self):
        manager, states = self.replay(1, [202, 205])
        self.assertEqual(states, [None, None])
        self.assertEqual([(t.exit_reason, t.quantity) for t in manager.completed_trades], [('Take Profit 1', 65)])

    def test_jump_through_both_targets_does_not_oversell(self):
        manager, states = self.replay(3, [205])
        self.assertEqual(states, [None])
        self.assertEqual([t.quantity for t in manager.completed_trades], [65, 130])

    def test_bsl_before_tp1(self):
        manager, states = self.replay(2, [199, 187])
        self.assertIsNone(states[-1])
        self.assertEqual(len(manager.completed_trades), 1)
        self.assertEqual(manager.completed_trades[0].exit_price, 187.)
        self.assertEqual(manager.completed_trades[0].quantity, 130)

    def test_tp1_then_stop_closes_only_remainder(self):
        manager, states = self.replay(2, [202, 200])
        self.assertIsNone(states[-1])
        self.assertEqual([t.quantity for t in manager.completed_trades], [65, 65])
        self.assertEqual(manager.completed_trades[-1].exit_price, 200.)
