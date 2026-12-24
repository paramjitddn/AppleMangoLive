"""Shared, causal APPLE measurements for research and the paper telemetry writer.

No permission, quantity, order, stop or access to a running strategy. Input
arrays end at the decision tick, including for equal timestamps.
"""
from bisect import bisect_right
from datetime import timedelta
from math import isfinite
from statistics import median

SECOND = 1_000_000
MICROSECOND = timedelta(microseconds=1)


def micros(dt):
    return round(dt.timestamp() * SECOND)


def observe(spec, times, prices, atrs, efficiency):
    """One common calculation on the prefix through the decision. Times are integer us.

    Re-anchor each 30s lookback to the last accepted quote at/before the
    selected second. Its own ATR is the denominator. Never use a later tick
    sharing the entry timestamp. Missing evidence cannot mean zero hits.
    """
    gap = spec["max_gap"] * SECOND
    now = times[-1]

    def progress(seconds):
        cut = now - seconds * SECOND
        i = bisect_right(times, cut) - 1
        if i < 0 or cut - times[i] > gap:
            return None
        anchor = times[i] - spec["period"] * SECOND
        j = bisect_right(times, anchor, 0, i) - 1
        atr = atrs[i]
        if (j < 0 or anchor - times[j] > gap or not atr or not isfinite(atr) or atr <= 0
                or any(times[k] - times[k-1] > gap for k in range(j+1, i+1))):
            return None
        return round(float(prices[i] - prices[j]), 8) / float(atr)

    current = progress(0)
    readings = {f"atr_multiple_minus_{s}s": progress(s) for s in spec["offsets"]}
    hits = None if None in readings.values() else sum(x >= spec["threshold"] for x in readings.values())
    group = "ordinary"
    if current is None:
        group = "missing"
    elif current >= spec["threshold"]:
        if efficiency is None or not isfinite(efficiency) or hits is None:
            group = "missing"
        elif efficiency >= spec["efficiency_below"]:
            group = "higher_efficiency"
        elif not hits:
            group = "absent"
        elif hits >= spec["minimum_hits"]:
            group = "persistent"
        else:
            group = "intermittent"
    return dict(progress=current, efficiency=efficiency, **readings, hits=hits, cohort=group)


def metrics(spec, times, prices, atrs):
    """Arrays end at the decision tick. Equal timestamps keep their original order."""
    up, earlier = [], []
    result = dict(earlier_up_median=None, earlier_atr_median=None,
                  decision_atr=atrs[-1], atr_ratio=None, exhaustion=None)
    length = spec["changes"]
    for seconds in spec["offsets"]:
        cut = times[-1] - seconds * SECOND
        i = bisect_right(times, cut) - 1
        if (i < length or cut - times[i] > spec["max_gap"] * SECOND
                or not atrs[i] or not isfinite(atrs[i]) or atrs[i] <= 0
                or any(times[j]-times[j-1] > spec["max_gap"] * SECOND
                       for j in range(i-length+1, i+1))):
            return result
        up.append(sum(prices[j] > prices[j-1] for j in range(i-length+1, i+1)))
        earlier.append(atrs[i])
    if not atrs[-1] or not isfinite(atrs[-1]) or atrs[-1] <= 0:
        return result
    ratio = atrs[-1] / median(earlier)
    result.update(earlier_up_median=median(up), earlier_atr_median=median(earlier),
                  atr_ratio=ratio, exhaustion=median(up) >= spec["min_up"]
                  and ratio >= spec["min_atr_ratio"])
    return result


def review_zone_c(window, now, price, protection, slope, zones, rule):
    """F37-C for one permitted subsequent APPLE C entry. No allocation here.

    The rolling return includes the decision. The last ten seconds of price
    progress stop on the prior quote, including when timestamps tie.
    """
    if (window is None or not window.quotes or window.last != now
            or window.quotes[-1][:2] != (now, price)):
        return dict(cohort="missing", eligible=False, weak=False, restore=False)
    efficiency = (protection.get("recovery_efficiency_180s")
                  if protection.get("recovery_efficiency_180s_status") == "ok" else None)
    spec = dict(zones["f32_observation"], threshold=zones["apple_move_atr_max"])
    # Only differences matter. Anchor at zero to avoid a timestamp conversion
    # for every quote while retaining the exact microsecond boundaries.
    times, prices, atrs = zip(*(((q[0] - now) // MICROSECOND, q[1], q[3]) for q in window.quotes))
    row = observe(spec, times, prices, atrs, efficiency)
    if row["cohort"] == "persistent":
        row.update(metrics(spec, times, prices, atrs))
    cut = times[-1] - rule["recent_seconds"] * SECOND
    k = bisect_right(times, cut, 0, len(times) - 1) - 1
    move = round(prices[-2] - prices[k], 8) if k >= 0 else None
    if slope is not None and not isfinite(slope):
        slope = None
    efficient = row["cohort"] == "higher_efficiency"
    persistent = row["cohort"] == "persistent" and row["exhaustion"] is False
    eligible = move is not None and slope is not None and (efficient or persistent)
    weak = eligible and efficient and price >= rule["premium_min"] and slope < 0 and move < 0
    row.update(pre10=move, atr_slope=slope, eligible=eligible, weak=weak,
               restore=eligible and not weak)
    return row
