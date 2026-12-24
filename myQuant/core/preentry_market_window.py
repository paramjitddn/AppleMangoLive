"""Past/current quote-only rolling market state, independent of entry gates."""
from collections import deque
from datetime import datetime, timedelta
from dataclasses import dataclass
import math
from bisect import insort, bisect_left, bisect_right


REBOUND_ANALYSIS_FIELDS = (
    "rebound_180s_status",
    "rebound_pre_low_peak_180s",
    "rebound_low_180s",
    "rebound_decline_points_180s",
    "rebound_decline_fraction_180s",
    "rebound_decline_seconds_180s",
    "rebound_points_180s",
    "rebound_size_atr_180s",
    "rebound_age_seconds_180s",
    "rebound_points_per_second_180s",
    "rebound_retracement_fraction_180s",
    "rebound_unrecovered_fraction_180s",
    "rebound_giveback_points_180s",
    "rebound_giveback_atr_180s",
    "rebound_last_5s_gain_fraction_180s",
)


P1_SHADOW_EMA_WINDOWS = {
    "OBSERVE_P1_LOW_IN_RANGE_BOUNCE": ("fast_ema_advance_15s", 15, 4),
    "OBSERVE_P1_ELEVATED_ATR_REBOUND": ("ema_gap_change_30s", 30, 5),
}


PRICE_PATH_QUALITY_VALUE_STATUS = (
    ("signed_drift_fraction_300s", "signed_drift_fraction_300s_status"),
    ("directional_efficiency_300s", "directional_efficiency_300s_status"),
    ("prior_150s_directional_efficiency", "prior_150s_directional_efficiency_status"),
    ("range_300s_atr", "range_300s_atr_status"),
    ("fast_ema_advance_30s_atr", "fast_ema_advance_30s_atr_status"),
    ("past150_up2_then_up5_fraction", "past150_up2_then_up5_fraction_status"),
    ("last_30s_move_points", "last_30s_status"),
)
PRICE_PATH_QUALITY_FIELDS = tuple(metric for metric, _ in PRICE_PATH_QUALITY_VALUE_STATUS)
ENTRY_QUALITY_VALUE_STATUS = (
    *PRICE_PATH_QUALITY_VALUE_STATUS,
    ("rebound_decline_atr_180s", "rebound_decline_atr_180s_status"),
    ("ema_gap_delta_last5_atr", "ema_gap_delta_last5_status"),
)
ENTRY_QUALITY_FIELDS = tuple(metric for metric, _ in ENTRY_QUALITY_VALUE_STATUS)
ENTRY_QUALITY_TELEMETRY_FIELDS = tuple(key for pair in ENTRY_QUALITY_VALUE_STATUS for key in pair)

OPPORTUNITY_HALF_SECONDS = 75
OPPORTUNITY_WINDOWS = 4
OPPORTUNITY_HISTORY_SECONDS = 2 * OPPORTUNITY_HALF_SECONDS * OPPORTUNITY_WINDOWS
OPPORTUNITY_BOUNDARIES = tuple(range(0, OPPORTUNITY_HISTORY_SECONDS + 1, OPPORTUNITY_HALF_SECONDS))
QUALITY_BOUNDARIES = tuple(sorted({30, 180, 300, *OPPORTUNITY_BOUNDARIES[1:]}))


@dataclass(frozen=True, slots=True)
class _PricePathQuote:
    timestamp: datetime
    price: float
    movement: float
    gaps: int
    sequence: int
    fast_ema: float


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
        self._rebound_metrics = None
        # Each deque retains the last quote at or before its boundary and all
        # subsequent quotes. The deques reference the same observations.
        self._quality_history = {seconds: deque() for seconds in QUALITY_BOUNDARIES}
        self._quality_highs = deque()
        self._quality_lows = deque()
        # Each maximum covers the inclusive anchored 75-second segment ending
        # at T-seconds. Together they describe four completed 150s windows.
        self._opportunity_highs = {seconds: deque() for seconds in OPPORTUNITY_BOUNDARIES[:-1]}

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
        quote = (timestamp, price, fast < slow, atr, fast, fast - slow)
        if atr is not None:
            insort(self.atr_values, atr)
        self.quotes.append(quote)
        self._rebound_metrics = None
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
        self._update_quality_history(timestamp, price, fast)

    @staticmethod
    def _append_high(queue, quote):
        while queue and queue[-1].price <= quote.price:
            queue.pop()
        queue.append(quote)

    def _update_quality_history(self, timestamp, price, fast):
        """Maintain price-path sums and extrema in amortized constant time."""
        five_minutes = self._quality_history[300]
        previous = five_minutes[-1] if five_minutes else None
        quote = _PricePathQuote(
            timestamp=timestamp, price=price,
            movement=previous.movement + abs(price - previous.price) if previous else 0.0,
            gaps=previous.gaps + int((timestamp - previous.timestamp).total_seconds() > 5)
            if previous else 0,
            sequence=previous.sequence + 1 if previous else 0,
            fast_ema=fast,
        )
        self._append_high(self._quality_highs, quote)
        while self._quality_lows and self._quality_lows[-1].price >= price:
            self._quality_lows.pop()
        self._quality_lows.append(quote)
        self._append_high(self._opportunity_highs[0], quote)
        for seconds, history in self._quality_history.items():
            segment_highs = self._opportunity_highs.get(seconds)
            if not history and segment_highs is not None:
                self._append_high(segment_highs, quote)
            history.append(quote)
            cutoff = timestamp - timedelta(seconds=seconds)
            # The latest BEFORE/AT boundary quote wins even for equal timestamps.
            while len(history) > 1 and history[1].timestamp <= cutoff:
                expired = history.popleft()
                # Every quote entering an older segment is included in its
                # maximum, even when the boundary advances several quotes.
                if segment_highs is not None:
                    self._append_high(segment_highs, history[0])
                if seconds == 300:
                    if self._quality_highs[0] is expired:
                        self._quality_highs.popleft()
                    if self._quality_lows[0] is expired:
                        self._quality_lows.popleft()
        for seconds, highs in self._opportunity_highs.items():
            start = self._quality_history[seconds + OPPORTUNITY_HALF_SECONDS][0]
            while highs and highs[0].sequence < start.sequence:
                highs.popleft()

    @staticmethod
    def _quality_segment_status(start, end, start_boundary, end_boundary):
        if start.timestamp > start_boundary or end.timestamp > end_boundary:
            return "INCOMPLETE_HISTORY"
        if (start is end or start.gaps != end.gaps
                or (start_boundary - start.timestamp).total_seconds() > 5
                or (end_boundary - end.timestamp).total_seconds() > 5):
            return "QUOTE_GAP"
        if not math.isfinite(end.movement - start.movement):
            return "INVALID_QUOTE"
        return "READY"

    @staticmethod
    def _in_entry_atr(value, status, entry_atr):
        if status != "READY":
            return None, status
        if entry_atr is None or not math.isfinite(entry_atr) or entry_atr <= 0:
            return None, "ATR_UNAVAILABLE"
        ratio = value / entry_atr
        return (ratio, "READY") if math.isfinite(ratio) else (None, "INVALID_QUOTE")

    def _target_opportunity_fraction(self, end):
        """Fraction of four completed windows that enabled +2 then +5 points.

        Use the maximum within the first 75 seconds and the maximum through
        the full 150 seconds, inclusive of the last quote at each boundary.
        No window extends beyond the decision quote.
        """
        start = self._quality_history[OPPORTUNITY_HISTORY_SECONDS][0]
        status = self._quality_segment_status(
            start, end, end.timestamp - timedelta(seconds=OPPORTUNITY_HISTORY_SECONDS), end.timestamp,
        )
        if status != "READY":
            return None, status
        anchors = {0: end}
        for seconds in OPPORTUNITY_BOUNDARIES[1:]:
            anchors[seconds] = self._quality_history[seconds][0]
        for seconds in OPPORTUNITY_BOUNDARIES[:-1]:
            earlier = seconds + OPPORTUNITY_HALF_SECONDS
            status = self._quality_segment_status(
                anchors[earlier], anchors[seconds],
                end.timestamp - timedelta(seconds=earlier), end.timestamp - timedelta(seconds=seconds),
            )
            if status != "READY":
                return None, status
        qualified = 0
        window_seconds = 2 * OPPORTUNITY_HALF_SECONDS
        for seconds in range(0, OPPORTUNITY_HISTORY_SECONDS, window_seconds):
            origin = anchors[seconds + window_seconds].price
            first_high = self._opportunity_highs[seconds + OPPORTUNITY_HALF_SECONDS][0].price
            final_high = self._opportunity_highs[seconds][0].price
            if first_high - origin >= 2.0 - 1e-8 and max(first_high, final_high) - origin >= 5.0 - 1e-8:
                qualified += 1
        return qualified / OPPORTUNITY_WINDOWS, "READY"

    def entry_quality_snapshot(self, *, timestamp=None, entry_atr=None):
        """Causal price-path quality and completed target-opportunity measurements.

        Use the last accepted quote at or before each endpoint. The earlier
        150-second interval ends at T-30. All measurements require complete
        coverage of their own interval with gaps <= 5s. ATR-normalized values
        use the current canonical entry ATR.
        """
        five_minutes = self._quality_history[300]
        drift = efficiency = prior_efficiency = None
        range_atr = fast_advance_atr = recent_move = opportunity = None
        if not five_minutes:
            status_300 = status_prior = status_30 = status_range = status_fast = status_opportunity = self.status
        elif timestamp is not None and timestamp != self.last:
            status_300 = status_prior = status_30 = status_range = status_fast = status_opportunity = "DECISION_QUOTE_UNAVAILABLE"
        else:
            end = five_minutes[-1]
            start_300 = five_minutes[0]
            span = None
            status_300 = self._quality_segment_status(
                start_300, end, end.timestamp - timedelta(seconds=300), end.timestamp,
            )
            if status_300 == "READY":
                change = end.price - start_300.price
                span = self._quality_highs[0].price - self._quality_lows[0].price
                movement = end.movement - start_300.movement
                if not math.isfinite(span) or not math.isfinite(change):
                    status_300 = "INVALID_QUOTE"
                else:
                    drift = change / span if span else 0.0
                    efficiency = change / movement if movement else 0.0
            range_atr, status_range = self._in_entry_atr(span, status_300, entry_atr)
            start_prior = self._quality_history[180][0]
            end_prior = self._quality_history[30][0]
            status_prior = self._quality_segment_status(
                start_prior, end_prior,
                end.timestamp - timedelta(seconds=180), end.timestamp - timedelta(seconds=30),
            )
            if status_prior == "READY":
                change = end_prior.price - start_prior.price
                movement = end_prior.movement - start_prior.movement
                prior_efficiency = change / movement if movement else 0.0
            status_30 = self._quality_segment_status(
                end_prior, end, end.timestamp - timedelta(seconds=30), end.timestamp,
            )
            fast_advance = None
            if status_30 == "READY":
                recent_move = end.price - end_prior.price
                fast_advance = end.fast_ema - end_prior.fast_ema
            fast_advance_atr, status_fast = self._in_entry_atr(fast_advance, status_30, entry_atr)
            opportunity, status_opportunity = self._target_opportunity_fraction(end)
        return {
            "signed_drift_fraction_300s": drift,
            "signed_drift_fraction_300s_status": status_300,
            "directional_efficiency_300s": efficiency,
            "directional_efficiency_300s_status": status_300,
            "prior_150s_directional_efficiency": prior_efficiency,
            "prior_150s_directional_efficiency_status": status_prior,
            "range_300s_atr": range_atr,
            "range_300s_atr_status": status_range,
            "fast_ema_advance_30s_atr": fast_advance_atr,
            "fast_ema_advance_30s_atr_status": status_fast,
            "past150_up2_then_up5_fraction": opportunity,
            "past150_up2_then_up5_fraction_status": status_opportunity,
            "last_30s_move_points": recent_move,
            "last_30s_status": status_30,
        }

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

    def entry_candidate_metrics(self, rule_id, ema_gap_delta_last5, entry_atr, *, timestamp=None):
        """Observe signed price moves and EMA growth for a classified decision."""
        if not rule_id or rule_id == "BASELINE_UNCLASSIFIED":
            return {}

        prior_move = recent_move = None
        prior_status = recent_status = self.status
        if self.quotes and timestamp is not None and self.last != timestamp:
            prior_status = recent_status = "DECISION_QUOTE_UNAVAILABLE"
        elif self.quotes:
            quotes = list(self.quotes)
            if self.quote_before_boundary is not None:
                quotes.insert(0, self.quote_before_boundary)
            times = [quote[0] for quote in quotes]
            now = times[-1]
            boundary_30s = now - timedelta(seconds=30)
            prior_move, prior_status = self._price_move(
                quotes, times, now - timedelta(seconds=180), boundary_30s
            )
            recent_move, recent_status = self._price_move(quotes, times, boundary_30s, now)

        ema_growth = None
        if entry_atr is None or not math.isfinite(entry_atr) or entry_atr <= 0:
            ema_status = "ATR_UNAVAILABLE"
        elif ema_gap_delta_last5 is None or not math.isfinite(ema_gap_delta_last5):
            ema_status = "EMA_GAP_UNAVAILABLE"
        else:
            ema_growth = ema_gap_delta_last5 / entry_atr
            ema_status = "READY" if math.isfinite(ema_growth) else "EMA_GAP_UNAVAILABLE"
            if ema_status != "READY":
                ema_growth = None

        return {
            "prior_150s_move_points": prior_move,
            "prior_150s_status": prior_status,
            "last_30s_move_points": recent_move,
            "last_30s_status": recent_status,
            "ema_gap_delta_last5_atr": ema_growth,
            "ema_gap_delta_last5_status": ema_status,
        }

    @staticmethod
    def apple_metric_aliases(rule_id, metrics):
        """Preserve the Apple-specific fields used by existing consumers."""
        if not (rule_id or "").startswith("ENTRY_APPLE_"):
            return {}
        return {f"apple_{key}": value for key, value in metrics.items()}

    def apple_entry_metrics(self, rule_id, ema_gap_delta_last5, entry_atr):
        """Preserve the API used by Apple sizing and historical analysis."""
        if not (rule_id or "").startswith("ENTRY_APPLE_"):
            return {}
        return self.apple_metric_aliases(rule_id, self.entry_candidate_metrics(
            rule_id, ema_gap_delta_last5, entry_atr,
        ))

    @staticmethod
    def _price_move(quotes, times, start, end):
        first = bisect_right(times, start) - 1
        last = bisect_right(times, end) - 1
        if first < 0 or last < 0:
            return None, "INCOMPLETE_HISTORY"
        if ((start - times[first]).total_seconds() > 5
                or (end - times[last]).total_seconds() > 5
                or any((times[i] - times[i-1]).total_seconds() > 5
                       for i in range(first+1, last+1))):
            return None, "QUOTE_GAP"
        return quotes[last][1] - quotes[first][1], "READY"

    def p1_shadow_ema_metrics(self, warning_rule_ids):
        """Freeze entry-time EMA changes for the matched P1 shadow rules."""
        return {
            label: self._ema_change(seconds, quote_index)
            for rule_id, (label, seconds, quote_index) in P1_SHADOW_EMA_WINDOWS.items()
            if rule_id in warning_rule_ids
        }

    def _ema_change(self, seconds, quote_index):
        result = {"points": None, "atr": None, "status": "INCOMPLETE_HISTORY"}
        if not self.quotes:
            result["status"] = self.status
            return result
        if (self.last - self.first).total_seconds() < seconds:
            return result

        cutoff = self.last - timedelta(seconds=seconds)
        newest = self.quotes[-1]
        next_time = self.last
        for quote in reversed(self.quotes):
            if (next_time - quote[0]).total_seconds() > 5:
                break
            if quote[0] <= cutoff:
                if (cutoff - quote[0]).total_seconds() > 5:
                    break
                points = newest[quote_index] - quote[quote_index]
                atr = newest[3]
                return {
                    "points": points,
                    "atr": points / atr if atr is not None else None,
                    "status": "READY" if atr is not None else "ATR_UNAVAILABLE",
                }
            next_time = quote[0]

        result["status"] = "QUOTE_GAP"
        return result

    def rebound_snapshot(self):
        """Describe the decline into the latest three-minute low and the rebound after it."""
        if self._rebound_metrics is None:
            self._rebound_metrics = self._calculate_rebound_metrics()
        return dict(self._rebound_metrics)

    def _calculate_rebound_metrics(self):
        result = dict.fromkeys(REBOUND_ANALYSIS_FIELDS)
        result['rebound_180s_status'] = self.status
        if self.status != 'READY':
            return result

        quotes = list(self.quotes)
        cutoff = self.last - timedelta(seconds=self.seconds)
        boundary = self.quote_before_boundary
        # A close quote before the cutoff establishes coverage, but only
        # quotes inside the window can become a peak or a low.
        boundary_time = boundary[0] if boundary is not None else cutoff
        if ((quotes[0][0] - boundary_time).total_seconds() > 5
                or (quotes[0][0] - cutoff).total_seconds() > 5
                or any((right[0] - left[0]).total_seconds() > 5
                       for left, right in zip(quotes, quotes[1:]))):
            result['rebound_180s_status'] = 'QUOTE_GAP'
            return result

        # Choose the latest occurrence when a price ties, so a retest of the
        # low resets the rebound age even if the market never breaks that low.
        low_index = min(range(len(quotes)), key=lambda i: (quotes[i][1], -i))
        low_time, low_price = quotes[low_index][:2]
        peak_time, peak_price = max(
            enumerate(quotes[:low_index + 1]), key=lambda item: (item[1][1], item[0])
        )[1][:2]
        price = quotes[-1][1]
        atr = quotes[-1][3]
        decline = peak_price - low_price
        rebound = price - low_price
        age = (self.last - low_time).total_seconds()
        giveback = max(quote[1] for quote in quotes[low_index:]) - price
        late_boundary = self.last - timedelta(seconds=5)
        late_reference = next(
            (quote[1] for quote in reversed(quotes[low_index:]) if quote[0] <= late_boundary),
            low_price,
        )
        result.update(
            rebound_180s_status='READY' if decline > 0 else 'NO_ORDERED_DECLINE',
            rebound_pre_low_peak_180s=peak_price,
            rebound_low_180s=low_price,
            rebound_decline_points_180s=decline,
            rebound_decline_fraction_180s=decline / peak_price if peak_price > 0 else None,
            rebound_decline_seconds_180s=(low_time - peak_time).total_seconds(),
            rebound_points_180s=rebound,
            rebound_size_atr_180s=rebound / atr if atr else None,
            rebound_age_seconds_180s=age,
            rebound_points_per_second_180s=rebound / age if age else None,
            rebound_retracement_fraction_180s=rebound / decline if decline > 0 else None,
            rebound_unrecovered_fraction_180s=(peak_price - price) / decline if decline > 0 else None,
            rebound_giveback_points_180s=giveback,
            rebound_giveback_atr_180s=giveback / atr if atr else None,
            rebound_last_5s_gain_fraction_180s=(price - late_reference) / rebound if rebound > 0 else None,
        )
        return result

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
