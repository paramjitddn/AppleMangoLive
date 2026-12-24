"""APPLE observations shared by the telemetry writer and the offline study.

The calculation has no permission, sizing or broker side effects. FILE_PAPER
can opt into enforcing the same matches as the study. Input ends on the exact
decision tick, including when multiple ticks share a timestamp.
"""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from typing import Mapping
from math import isfinite


def measure(window, tick_count, features, spec):
    """Use integer paise for price comparisons, including exact boundaries."""
    times = [q[0] for q in window.quotes]
    prices = [round(q[1] * 100) for q in window.quotes]
    green, delta, gap, drift = (features.get(k) for k in (
        "green_ticks", "momentum_delta_last3", "entry_ema_gap_signed", "signed_drift_fraction_30s"))
    info = dict(green_ticks=green, momentum_delta_last3=delta, ema_gap=gap, drift30=drift,
                activity_points=None, activity_ticks=0, recovery_status="short",
                rise_paise=None, path_paise=None, recovery_efficiency=None,
                history_2c="short", previous_paise=None, vote_29=None, vote_30=None, vote_31=None,
                votes=None, match_1d=False, match_2c=False)
    if len(times) < 2:
        return info
    now = times[-1]
    slack = timedelta(seconds=spec["apple_anchor_gap_seconds"])

    def prior(seconds):
        return bisect_right(times, now - timedelta(seconds=seconds), 0, len(times)-1) - 1

    def path(start, end):
        return sum(abs(prices[i] - prices[i-1]) for i in range(start+1, end+1))

    def valid(*values):
        return all(v is not None and isfinite(v) for v in values)

    # 1D. Count moves from the last quote at/before T-10 to the penultimate
    # quote. Recovery starts at the LAST visit to the 180-second low.
    anchor = prior(10)
    count = len(times) - 2 - anchor
    quiet = inefficient = False
    if anchor >= 0 and count > 0 and now - times[anchor] <= timedelta(seconds=10) + slack:
        movement = path(anchor, len(times)-2)
        info.update(activity_points=movement / (100*count), activity_ticks=count)
        quiet = movement < spec["apple_activity_max_paise"] * count
    if window.status == "READY":
        tolerance = timedelta(seconds=spec["apple_recovery_gap_seconds"])
        before = window.quote_before_boundary
        if ((before and times[0] - before[0] > tolerance)
                or times[0] - (now - timedelta(seconds=180)) > tolerance
                or any(b-a > tolerance for a, b in zip(times, times[1:]))):
            info["recovery_status"] = "gap"
        else:
            low = len(prices) - 1 - prices[::-1].index(min(prices))
            rise = prices[-1] - prices[low]
            total = path(low, len(prices)-1)
            info.update(rise_paise=rise, path_paise=total, recovery_status="ok" if total else "flat",
                        recovery_efficiency=rise/total if total else None)
            inefficient = 10_000 * rise < spec["apple_efficiency_max_bps"] * total
    split = spec["apple_green_split"]
    info["match_1d"] = bool(quiet and inefficient and valid(green, delta, gap, drift)
                            and green >= split and delta > 0 and 0 <= gap < spec["apple_gap_max"]
                            and drift > 0)

    # 2C. All four anchors slide together. The last price comparison uses
    # the previous accepted tick, even if its timestamp equals this tick's.
    start = prior(31)
    info["previous_paise"] = prices[-2]
    if (start >= 0 and tick_count - len(times) + start >= 49
            and times[start] - window.first >= timedelta(seconds=30)):
        if (now - times[start] > timedelta(seconds=31) + slack
                or any(times[i]-times[i-1] > slack for i in range(start+1, len(times)))):
            info["history_2c"] = "gap"
        else:
            votes = 0
            for offset in (-1, 0, 1):
                a, b, c, d = (prices[prior(k + offset)] for k in (30, 15, 10, 5))
                vote = a > b > d and prices[-2] < c
                info[f"vote_{30 + offset}"] = vote
                votes += vote
            info.update(history_2c="ok", votes=votes,
                        match_2c=bool(valid(green, delta) and green < split and delta <= 0
                                      and votes >= spec["apple_votes_required"]))
    return info


def observation_metrics(info):
    """Keep the simulated veto and warning evidence comparable."""
    return {
        "pre_entry_activity_10s": info["activity_points"],
        "recovery_efficiency_180s": info["recovery_efficiency"],
        "preceding_weakness_votes": info["votes"],
        "recovery_efficiency_180s_status": info["recovery_status"],
        "preceding_weakness_status": info["history_2c"],
    }


# The CSV identifiers are always diagnostic. Only the frozen FILE_PAPER
# setting enables the separate APPLE_1D / APPLE_2C decision reasons.
APPLE_WARNINGS = {
    "AVOID_APPLE_INEFFICIENT_RECOVERY": "match_1d",
    "AVOID_APPLE_PERSISTENT_WEAKNESS": "match_2c",
}


@dataclass(frozen=True)
class AppleObservation:
    """One decision-time snapshot shared by permission and execution evidence."""

    quotes: tuple
    first: datetime
    status: str
    quote_before_boundary: tuple | None
    tick_count: int
    features: object
    spec: Mapping
    rows: tuple

    @classmethod
    def capture(cls, window, tick_count, audit):
        # Quote tuples, features and enabled rows are immutable. Never send
        # a rolling deque or the strategy to the background writer.
        rules = audit.avoid_rules
        return cls(tuple(window.quotes), window.first, window.status,
                   window.quote_before_boundary, tick_count, audit.features,
                   rules.apple_spec, rules.apple_warnings)

    @cached_property
    def result(self):
        # Only the existing telemetry thread calls this. Either queue item
        # can be dropped independently without losing the other's evidence.
        info = measure(self, self.tick_count, vars(self.features), self.spec)
        metrics = observation_metrics(info)
        matched = tuple(row for row in self.rows if info[APPLE_WARNINGS[row.avoid_rule_id]])
        return metrics, matched

    def annotate(self, metrics, telemetry):
        values, matched = self.result
        metrics.update(values)
        # The decision owns the original lists. Append to diagnostic copies.
        if matched:
            telemetry["avoid_warning_rule_ids"] = [
                *(telemetry.get("avoid_warning_rule_ids") or ()), *(r.avoid_rule_id for r in matched)]
            telemetry["avoid_warning_reasons"] = [
                *(telemetry.get("avoid_warning_reasons") or ()), *(r.reason for r in matched)]
