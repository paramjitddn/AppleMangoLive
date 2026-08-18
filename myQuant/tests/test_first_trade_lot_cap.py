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
    def _manager(self) -> PositionManager:
        config = create_config_from_defaults(RunProfile.FILE_PAPER)
        frozen = validate_and_freeze_config(config)
        self.assertEqual(frozen["risk"]["first_trade_lots"], 1)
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
        self.assertEqual(manager.positions[first_id].initial_quantity, 65)

        second_id = manager.open_position(
            "NIFTY18AUG2624600PE",
            200.0,
            first_time + timedelta(minutes=1),
            first_time + timedelta(minutes=1),
            lots_override=6,
        )
        self.assertIsNotNone(second_id)
        # The second entry is not subject to the first-trade cap. Its five
        # lots here reflect the normal risk calculation after the first
        # position's capital reservation.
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
        self.assertEqual(manager.positions[position_id].initial_quantity, 65)


if __name__ == "__main__":
    unittest.main()
