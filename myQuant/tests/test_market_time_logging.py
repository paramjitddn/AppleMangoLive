from datetime import datetime, timezone
import logging
import unittest
from unittest.mock import patch

from myQuant.utils.clock import configure_market_timezone
from myQuant.utils.logger import MarketTimeFormatter


class MarketTimeLoggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        configure_market_timezone("Asia/Kolkata")

    def test_formatter_uses_captured_record_time_without_reading_clock(self) -> None:
        formatter = MarketTimeFormatter(
            "%(asctime)s %(levelname)s %(message)s"
        )
        record = logging.LogRecord(
            name="clock-test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="captured",
            args=(),
            exc_info=None,
        )
        record.created = datetime(
            2026,
            8,
            20,
            8,
            30,
            19,
            882000,
            tzinfo=timezone.utc,
        ).timestamp()

        with patch(
            "myQuant.utils.clock._instant",
            side_effect=AssertionError("formatter must not read trading clock"),
        ):
            rendered = formatter.format(record)

        self.assertEqual(
            rendered,
            "2026-08-20T14:00:19.882+05:30 INFO captured",
        )


if __name__ == "__main__":
    unittest.main()
