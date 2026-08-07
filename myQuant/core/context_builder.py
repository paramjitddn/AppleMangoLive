"""
context_builder.py - Pure factual context helper.

Observer-only responsibility:
- maintain EMA/streak descriptive state
- emit factual context for the Decider

It must not own reclaim/cooldown anchors or interpret Decider-owned thresholds.
"""
from collections import deque
from datetime import datetime
from typing import Any, Dict

from myQuant.core.indicators import IncrementalEMA


class ContextBuilder:
    def __init__(self):
        # Observer-only trackers
        self.ema9_tracker = IncrementalEMA(period=9)
        self.ema9_values = deque(maxlen=2)
        self.ema9_positive_streak = 0

    def update_tick(self, price: float, timestamp: datetime) -> None:
        """Advance observer-only EMA/streak trackers on every tick."""
        _ = timestamp
        if price is None:
            return

        val = self.ema9_tracker.update(price)
        self.ema9_values.append(val)

        if len(self.ema9_values) == 2:
            if self.ema9_values[-1] > self.ema9_values[-2]:
                self.ema9_positive_streak += 1
            else:
                self.ema9_positive_streak = 0

    def build_context(
        self,
        current_time: datetime,
        current_price: float,
        momentum_quality: float,
        daily_trades: int,
    ) -> Dict[str, Any]:
        """
        Emit observer facts only.
        No cooldown / reclaim conclusions are produced here.
        """
        return {
            "current_time": current_time,
            "current_price": current_price,
            "ema_positive_streak": self.ema9_positive_streak,
            "momentum_quality": momentum_quality,
            "daily_trades": daily_trades,
        }
