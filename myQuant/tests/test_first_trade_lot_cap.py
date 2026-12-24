from datetime import datetime, timedelta, timezone
import unittest

from myQuant.core.position_manager import PositionManager
from myQuant.live.profiles.file_paper import DummyCapital
from myQuant.utils.config_helper import (
    RunProfile,
    create_config_from_defaults,
    validate_and_freeze_config,
)


class FirstTradeLotCapTests(unittest.TestCase):
    def _manager(self, *, first_trade_lots: int | None = None) -> PositionManager:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        if first_trade_lots is not None:
            config["risk"]["first_trade_lots"] = first_trade_lots
        frozen = validate_and_freeze_config(config)
        expected_lots = 2 if first_trade_lots is None else first_trade_lots
        self.assertEqual(frozen["risk"]["first_trade_lots"], expected_lots)
        return PositionManager(frozen, DummyCapital(frozen))

    def test_permission_layer_override_cannot_bypass_first_trade_cap(self) -> None:
        manager = self._manager()
        first_time = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)

        first_id = manager.open_position(
            "NIFTY18AUG2624600PE",
            200.0,
            first_time,
            first_time,
            lots_override=6,
        )
        self.assertIsNotNone(first_id)
        self.assertEqual(manager.positions[first_id].initial_quantity, 130)

        close_time = first_time + timedelta(seconds=30)
        self.assertTrue(
            manager.close_position_full(
                first_id,
                200.0,
                close_time,
                "CONFIRMED_CLOSE",
                close_time,
            )
        )
        self.assertNotIn(first_id, manager.positions)

        second_id = manager.open_position(
            "NIFTY18AUG2624600PE",
            200.0,
            first_time + timedelta(minutes=1),
            first_time + timedelta(minutes=1),
            lots_override=6,
        )
        self.assertIsNotNone(second_id)
        # The two-lot cap has cleared. A scratch trade used 108.84 in fees,
        # leaving 4,891.16. Six lots need 4,903.14, so only five fit.
        self.assertAlmostEqual(manager.daily_realized_pnl(close_time), -108.842568)
        self.assertEqual(manager.positions[second_id].initial_quantity, 325)

    def test_calculated_first_trade_size_is_also_capped(self) -> None:
        manager = self._manager()
        first_time = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)

        position_id = manager.open_position(
            "NIFTY18AUG2624600PE",
            200.0,
            first_time,
            first_time,
        )
        self.assertIsNotNone(position_id)
        self.assertEqual(manager.positions[position_id].initial_quantity, 130)

    def test_first_trade_cap_is_configurable_not_hardcoded(self) -> None:
        manager = self._manager(first_trade_lots=3)
        first_time = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)

        position_id = manager.open_position(
            "NIFTY18AUG2624600PE",
            200.0,
            first_time,
            first_time,
            lots_override=6,
        )

        self.assertIsNotNone(position_id)
        self.assertEqual(manager.positions[position_id].initial_quantity, 195)


if __name__ == "__main__":
    unittest.main()
