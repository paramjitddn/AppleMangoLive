"""Past/current quote-only rolling market state, independent of entry gates."""
from collections import deque
from datetime import timedelta
import math
from bisect import insort, bisect_left


class PreentryMarketWindow:
    seconds = 180

    def __init__(self):
        self.reset()

    def reset(self):
        self.quotes = deque()
        self.quote_before_boundary = None
        self.atr_values = []
        self.highs = deque()
        self.lows = deque()
        self.negative = 0
        self.first = self.last = None
        self.status = 'INCOMPLETE_HISTORY'

    def update(self, timestamp, price, fast, slow, atr=None):
        try:
            price, fast, slow = map(float, (price, fast, slow))
            if not all(math.isfinite(v) for v in (price, fast, slow)):
                raise ValueError('nonfinite quote')
            timestamp.date()
        except (ValueError, TypeError, AttributeError):
            self.reset()
            self.status = 'INVALID_QUOTE'
            return
        if self.last is not None and (
            timestamp < self.last or timestamp.date() != self.last.date()
            or (timestamp-self.last).total_seconds() > self.seconds
        ):
            self.reset()
        if self.first is None:
            self.first = timestamp
        self.last = timestamp
        try:
            atr = float(atr)
            if not math.isfinite(atr) or atr <= 0:
                atr = None
        except (ValueError, TypeError):
            atr = None
        quote = (timestamp, price, fast < slow, atr)
        if atr is not None:
            insort(self.atr_values, atr)
        self.quotes.append(quote)
        self.negative += int(quote[2])
        while self.highs and self.highs[-1][1] < price:
            self.highs.pop()
        while self.lows and self.lows[-1][1] > price:
            self.lows.pop()
        self.highs.append(quote)
        self.lows.append(quote)
        cutoff = timestamp-timedelta(seconds=self.seconds)
        while self.quotes and self.quotes[0][0] < cutoff:
            old = self.quotes.popleft()
            self.quote_before_boundary = old
            self.negative -= int(old[2])
            if old[3] is not None:
                self.atr_values.pop(bisect_left(self.atr_values, old[3]))
        for queue in (self.highs, self.lows):
            while queue and queue[0][0] < cutoff:
                queue.popleft()
        self.status = 'READY' if (timestamp-self.first).total_seconds() >= self.seconds else 'INCOMPLETE_HISTORY'

    def signed_drift_fraction(self):
        if self.status != 'READY':
            return None
        cutoff = self.last - timedelta(seconds=self.seconds)
        reference = self.quote_before_boundary
        for quote in self.quotes:
            if quote[0] > cutoff:
                break
            reference = quote
        if reference is None or (cutoff - reference[0]).total_seconds() > 5:
            return None
        origin = reference[1]
        span = max(self.highs[0][1], origin) - min(self.lows[0][1], origin)
        return (self.quotes[-1][1] - origin) / span if span else 0.0

    def signed_drift_fraction_30s(self):
        """Signed 30-second move divided by the observed price range."""
        if self.last is None or self.first is None:
            return None
        if (self.last - self.first).total_seconds() < 30:
            return None
        cutoff = self.last - timedelta(seconds=30)
        reference = None
        reference_index = None
        for index, quote in enumerate(self.quotes):
            if quote[0] > cutoff:
                break
            reference = quote
            reference_index = index
        if reference is None or (cutoff - reference[0]).total_seconds() > 5:
            return None
        prices = [quote[1] for index, quote in enumerate(self.quotes) if index >= reference_index]
        span = max(prices) - min(prices)
        return (self.quotes[-1][1] - reference[1]) / span if span else 0.0

    def snapshot(self):
        ready = self.status == 'READY'
        high = self.highs[0][1] if ready else None
        low = self.lows[0][1] if ready else None
        flat = ready and high == low
        median_atr = None
        ratio = None
        if ready and self.quotes and len(self.atr_values) == len(self.quotes):
            n = len(self.atr_values)
            median_atr = (self.atr_values[(n-1)//2] + self.atr_values[n//2])/2
            ratio = self.quotes[-1][3]/median_atr if median_atr > 0 else None
        return {
            'signed_drift_fraction_30s': self.signed_drift_fraction_30s(),
            'entry_atr_to_median_180s': ratio,
            'market_window_180s_median_atr': median_atr,
            'bearish_ema_share_180s': self.negative/len(self.quotes) if ready else None,
            'price_range_position_180s': (self.quotes[-1][1]-low)/(high-low) if ready and not flat else None,
            'market_window_180s_status': 'FLAT_PRICE_RANGE' if flat else self.status,
            'market_window_180s_quotes': len(self.quotes),
            'market_window_180s_history_seconds': min(self.seconds, (self.last-self.first).total_seconds()) if self.last is not None else 0,
        }
