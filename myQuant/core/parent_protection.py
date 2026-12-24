"""F38-B protections for new PARENT decisions only. Never submit or size an order.

Use the existing raw quote window for price increments and the strategy's
deduplicated feature history for momentum. Each ends at the candidate tick.
"""
from bisect import bisect_right
from itertools import islice
from math import fsum, isfinite

from myQuant.core.apple_recovery import SECOND, micros


def _prior_slope(quotes, times, left):
    # OLS in points/sec, including the last quote at/before the left
    # boundary, excluding the decision. Preserve equal timestamps.
    xs = [(t - times[-1]) / SECOND for t in times[left:-1]]
    mean = fsum(xs) / len(xs)
    den = fsum((x - mean) ** 2 for x in xs)
    if not den:
        return None
    start = quotes[left][1]
    return fsum((x - mean) * (quotes[i][1] - start)
                for i, x in enumerate(xs, left)) / den


def repeated_veto(previous, window, tick, now, price):
    """Carry F33F only across uninterrupted copies, including non-candidate ticks."""
    if previous is None:
        return None
    original_tick, original_id, timestamp, original_price = previous
    count = tick - original_tick + 1
    if (now == timestamp and price == original_price and 2 <= count <= len(window.quotes)
            and all(q[0] == now and q[1] == price for q in islice(reversed(window.quotes), count))):
        return dict(status="repeated", signal="F33F_REPEAT", original_tick=original_tick,
                    original_decision_id=original_id)
    return None


def measure(window, now, price, momentum, policy):
    """Measure one otherwise permitted opportunity, using only its frozen settings."""
    if not window.quotes or window.last != now or window.quotes[-1][:2] != (now, price):
        raise ValueError("PARENT quote and decision are out of sync")
    spec = policy["parent_veto"]
    scores = list(momentum)[-4:]
    if len(scores) < 4 or any(x is None or not isfinite(x) for x in scores):
        return dict(status="missing_momentum", signal=None)
    quotes = list(window.quotes)
    if window.quote_before_boundary is not None:
        quotes.insert(0, window.quote_before_boundary)
    times = [micros(q[0]) for q in quotes]

    def anchor(seconds):
        return bisect_right(times, times[-1] - seconds * SECOND) - 1

    long, short = map(anchor, spec["lookbacks"])
    left = anchor(spec["seconds"])
    if min(long, short, left) < 0 or len(quotes) < 3:
        return dict(status="short_history", signal=None)

    move180 = round(price - quotes[long][1], 8)
    move30 = round(price - quotes[short][1], 8)
    delta = scores[-1] - scores[0]
    previous = round((quotes[-2][1] - quotes[-3][1]) * 100)
    final = round((price - quotes[-2][1]) * 100)
    slope = _prior_slope(quotes, times, left)
    signal = None
    if move180 < 0 and now.strftime("%H:%M:%S") >= spec["late_ist"] and delta == 0:
        signal = "F33E"
    elif (move180 > 0 and move30 > 0 and slope is not None and slope >= spec["min_slope"]
          and scores[-3] < scores[-2] == scores[-1] and 0 < final < previous):
        signal = "F33F"
    info = dict(status="measured", signal=signal, move180=move180, move30=move30,
                momentum_delta=delta, scores=scores[-3:], previous_paise=previous,
                final_paise=final, slope=slope, slope_quotes=len(times) - left - 1)
    if not signal:
        # F35-C and F38-B price recovery ends at the prior raw quote.
        reserve = policy["parent_reserve"]
        before = quotes[anchor(reserve["earlier_seconds"])][1]
        middle = quotes[anchor(reserve["recent_seconds"])][1]
        threshold = reserve["momentum_below"]
        recovery = policy["parent_recovery"]
        prior = quotes[-2][1]
        info.update(pre180=round(prior - quotes[anchor(recovery["trend_seconds"])][1], 8),
                    pre60=round(prior - quotes[anchor(recovery["recovery_seconds"])][1], 8),
                    earlier=round(middle - before, 8), recent=round(prior - middle, 8),
                    weak=scores[-1] < threshold and min(scores[-3:-1]) < threshold)
    return info


def reserve_hold(info, gaps, policy):
    """A hold keeps an allowed entry ordinary. It never vetoes the trade."""
    if info["status"] != "measured":
        return "incomplete_inputs"
    # F35-C uses the preceding decline and recovery, F36C the wider trend.
    # EMA lookback counts cached feature observations, not seconds or raw ticks.
    spec = policy["parent_recovery"]
    incomplete = (info["pre180"] < 0 < info["pre60"] and info["earlier"] > 0
                  and info["scores"][-1] <= spec["momentum_max"])
    lookback = spec["ema_lookback"]
    old = gaps[-1-lookback] if len(gaps) > lookback else None
    gap = gaps[-1] if gaps else None
    fresh = None
    if old is not None and gap is not None and isfinite(old) and isfinite(gap):
        fresh = old <= 0 < gap
    info.update(incomplete=incomplete, fresh=fresh, previous_gap=old, gap=gap)
    if info["weak"] and info["earlier"] < 0 < info["recent"]:
        return "weak_rebound"
    if incomplete and not fresh:
        return "incomplete_recovery" if fresh is False else "missing_crossover"
    return None


def weak_recovery(info, green, atr_slope, policy):
    """F38-B candidate. A reserve-eligible PARENT is exempt from this veto."""
    spec = policy["parent_weak"]
    info.update(green=green, atr_slope=atr_slope)
    if green is None or atr_slope is None or not isfinite(atr_slope) or not isfinite(green):
        info["status"] = "missing_recovery_inputs"
        return False
    return (info["earlier"] < 0 < info["recent"] and green <= spec["green_max"]
            and info["scores"][-1] <= spec["momentum_max"]
            and info["momentum_delta"] <= spec["delta_max"] and atr_slope > 0)
