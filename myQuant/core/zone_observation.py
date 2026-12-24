"""Gate F3.2. Paper evidence only. Never consulted by a BUY, SELL or sizing plan.

The engine records veto timestamps and passes immutable decision-time inputs
through its existing queue. Only the telemetry writer computes the comparison.
"""
from collections import deque
from datetime import datetime, timedelta
from math import isfinite
from types import SimpleNamespace

from myQuant.core.apple_observations import AppleObservation
from myQuant.core.apple_recovery import metrics, micros, observe
from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.core.zone_sizing import classify


def paper_observer(config):
    zones = config.get("risk", {}).get("zone_sizing", {})
    if (config.get("run_profile") in ("FILE_PAPER", "STREAM_PAPER")
            and zones.get("f32_observation", {}).get("enabled")):
        return ZoneObserver(zones, config["empirical_entry_permission"]["apple_observation"])
    return None


class ZoneObserver:
    def __init__(self, zones, apple):
        self.policy = zones
        self.apple = apple
        self.spec = dict(zones["f32_observation"], threshold=zones["apple_move_atr_max"])
        self.window = timedelta(seconds=zones["apple_window_seconds"])
        self.blocks = deque()
        self.rows = []  # Written only by EntryTelemetryWriter, exported with the workbook.

    def _expire(self, at):
        while self.blocks and at - self.blocks[0] > self.window:
            self.blocks.popleft()

    def decision(self, audit, decision, market, tick, records, pending):
        """After workflow return. Never called for working BUY rechecks."""
        if not decision.allowed:
            if (audit.matched_entry_rule_id == self.apple["apple_target"]
                    and decision.reason.startswith("AVOID_RULE_BLOCK:")):
                self._expire(audit.timestamp)
                self.blocks.append(audit.timestamp)
            return

        for event in (*(records or ()), pending):
            if not event or event.get("_rule_audit") is not audit:
                continue
            if audit.matched_entry_rule_id == self.apple["apple_target"] and market.last == audit.timestamp:
                # Reuse the warning snapshot. E1 protection already measured
                # efficiency, but persistence still needs the earlier quotes.
                event["_f32_apple"] = event.get("_apple_observation") or AppleObservation(
                    tuple(market.quotes), market.first, market.status, market.quote_before_boundary,
                    tick, audit.features, self.apple, (),
                )

    def filled(self, event, manager, position_id):
        """One fill consumes the preceding history, even if the queue is full."""
        try:
            if event is None:
                return
            at = datetime.fromisoformat(event["timestamp"])
            self._expire(at)
            plan = event["decision_telemetry"].get("zone_sizing")
            first = (plan["zone"] == "FIRST" if plan else
                     manager.entries_opened_on(manager.positions[position_id].entry_time) == 1)
            event["_f32_context"] = (first, len(self.blocks), self.blocks[-1] if self.blocks else None)
        finally:
            self.blocks.clear()

    def describe(self, event, context, snapshot):
        """Writer only. Do not consult a mutable strategy, trade ledger or later quote."""
        first, count, last = context
        decision = event["decision_telemetry"]
        analysis = event["analysis_telemetry"]
        rule = decision.get("matched_entry_rule_id")
        apple = rule == self.apple["apple_target"]
        at = datetime.fromisoformat(event["timestamp"])
        plan = decision.get("zone_sizing")
        original = plan["zone"] if plan else None
        drift = decision.get("signed_drift_fraction_180s")
        efficiency = analysis.get("recovery_efficiency_180s")
        status = analysis.get("recovery_efficiency_180s_status")
        recovery = {}
        window = None
        if apple and snapshot is not None and snapshot.quotes and snapshot.quotes[-1][0] == at:
            if status is None:
                evidence = snapshot.result[0]
                efficiency = evidence["recovery_efficiency_180s"]
                status = evidence["recovery_efficiency_180s_status"]
            if status != "ok" or efficiency is None or not isfinite(efficiency):
                efficiency = None
            times, prices, atrs = zip(*((micros(q[0]), q[1], q[3]) for q in snapshot.quotes))
            recovery = observe(self.spec, times, prices, atrs, efficiency)
            if recovery["cohort"] == "persistent":
                recovery.update(metrics(self.spec, times, prices, atrs))
            if original is None and not first:
                window = PreentryMarketWindow()
                window.last, window.status = at, snapshot.status
                window.quotes, window.quote_before_boundary = snapshot.quotes, snapshot.quote_before_boundary

        if first:
            original = "FIRST"
        elif original is None:
            # Sizing is OFF. Ask the same F1 classifier using a disposable copy
            # of telemetry, never the actual permission or its live window.
            copy = dict(decision, apple_protection=dict(recovery_efficiency_180s=efficiency,
                                                        recovery_efficiency_180s_status=status))
            original, _ = classify(self.policy, self.apple, SimpleNamespace(allowed=True, telemetry=copy),
                                   window, 0, at, last)

        label, reason = original, "unchanged"
        cohort = recovery.get("cohort")
        if first:
            reason = "first_trade"
        elif original == "B" and rule in self.spec["priority_candidates"]:
            label, reason = "A", "near_high_P" if rule.startswith("ENTRY_P_") else "rising_A55"
        elif apple and original == "C":
            if cohort == "higher_efficiency":
                label, reason = "B", "efficient_recovery"
            elif cohort == "persistent" and recovery.get("exhaustion") is False:
                label, reason = "B", "persistent_recovery"
            elif cohort is None or cohort == "missing" or (
                    cohort == "persistent" and recovery.get("exhaustion") is None):
                reason = "insufficient_history"
            elif cohort == "persistent":
                reason = "exhaustion_flag"
            elif cohort in ("absent", "intermittent"):
                reason = cohort
            elif (count and 0 <= recovery["progress"] < self.spec["threshold"]
                  and efficiency is not None and efficiency < self.policy["apple_efficiency_min"]):
                weak = count >= self.spec["weak_veto_count"] or (
                    drift is not None and drift <= self.spec["weak_drift_max"])
                reason = "post_veto_weak" if weak else "post_veto"

        return dict(original_zone=original, proposed_zone=label, reason=reason,
                    basis="sizing" if plan else "reference", prior_apple_vetoes=count,
                    veto_window_seconds=self.policy["apple_window_seconds"],
                    drift_180s=drift, recovery_multiple=recovery.get("progress"),
                    recovery_efficiency=efficiency, persistence_hits=recovery.get("hits"),
                    earlier_up_median=recovery.get("earlier_up_median"),
                    atr_ratio=recovery.get("atr_ratio"), exhaustion=recovery.get("exhaustion"))

    def annotate(self, event):
        # Strip internal objects before serialisation, including on failure.
        context = event.pop("_f32_context", None)
        snapshot = event.pop("_f32_apple", None)
        row = self.describe(event, context, snapshot)
        event["analysis_telemetry"]["f32"] = row
        meta = event["decision_telemetry"]
        self.rows.append(dict(decision_time=event["timestamp"], entry_rule=meta.get("matched_entry_rule_id"),
                              **row, entry_decision_id=meta.get("entry_decision_id"),
                              position_id=event["execution_telemetry"]["position_id"]))
