"""Gate E2.3. Study-only APPLE permissions for one protected FILE_PAPER session."""
from collections import deque
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path

from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tools import gate_e1 as e1, gate_apple_archive as archive
from myQuant.utils.config_helper import config_to_json_dict, validate_and_freeze_config

REFERENCE, A, B, BOTH = CASES = ("E23_REFERENCE", "E23_A", "E23_B", "E23_COMBINED")
PARAMETERS = dict(early_entries=2, block_window_seconds=75, min_blocks=5, min_reasons=2,
                  efficiency_below=0.125, momentum_min=60, move_atr_boundary=5,
                  high_efficiency_min=0.16)
VETO_A, VETO_B = "APPLE_E23_A", "APPLE_E23_B"
BLOCK = "AVOID_RULE_BLOCK:"


def build_case(path, case):
    if case not in CASES:
        raise ValueError("Unknown E2.3 policy")
    base = e1.build_case(path, "E1_PROTECTION")
    cfg = config_to_json_dict(base)
    cfg.update(gate_b32_case=case, gate_e23=dict(PARAMETERS, policy=case,
               enable_a=case in (A, BOTH), enable_b=case in (B, BOTH)))
    frozen = validate_and_freeze_config(cfg)
    if (dict(base, gate_b32_case=case, gate_e23=frozen["gate_e23"]) != dict(frozen)
            or (frozen["run_profile"], frozen["execution"]["kind"], frozen["capital"]["kind"],
                frozen["data_source"]["kind"]) != ("FILE_PAPER", "PAPER", "DUMMY", "FILE")
            or not frozen["file_apple_protection"]):
        raise ValueError("E2.3 requires the unchanged protected E1 FILE_PAPER profile")
    return frozen


def veto(row, spec):
    if spec["enable_a"] and row["match_a"]:
        return VETO_A
    if spec["enable_b"] and row["match_b"]:
        return VETO_B
    return ""


class History:
    """Reset block evidence on any actual BUY. Only filled APPLEs advance its ordinal."""

    def __init__(self, spec):
        self.spec = spec
        self.blocks = deque()
        self.fills = self.apples = 0

    def filled(self, apple):
        self.fills += 1
        self.apples += int(apple)
        self.blocks.clear()

    def blocked(self, now, reason):
        # Only the existing rules provide evidence. A/B must never generate
        # their own history, extend a veto, or count a warning as a block.
        if reason.startswith(BLOCK) and reason not in (BLOCK + VETO_A, BLOCK + VETO_B):
            self.blocks.append((now, reason[len(BLOCK):]))

    def observe(self, tick, meta, quotes):
        spec = self.spec
        times = [q[0] for q in quotes]
        now, price = quotes[-1][:2]
        start = now - timedelta(seconds=spec["block_window_seconds"])
        while self.blocks and self.blocks[0][0] < start:
            self.blocks.popleft()
        reasons = sorted({reason for _, reason in self.blocks})

        def move(seconds):
            # Ties use the last accepted tick at or before the anchor. The
            # input ends at this decision, even for repeated timestamps.
            amount, status = PreentryMarketWindow._price_move(
                quotes, times, now - timedelta(seconds=seconds), now)
            return round(amount, 8) if status == "READY" else None

        short, recent = move(10), move(30)
        atr, momentum = meta["entry_atr"], meta["momentum_quality"]
        progress = recent / atr if recent is not None and atr and isfinite(atr) and atr > 0 else None
        protection = meta["apple_protection"]
        efficiency = protection["recovery_efficiency_180s"]
        valid = (protection["recovery_efficiency_180s_status"] == "ok"
                 and efficiency is not None and isfinite(efficiency))
        early_weak = self.apples < spec["early_entries"] and valid and efficiency < spec["efficiency_below"]
        match_a = (early_weak and len(self.blocks) >= spec["min_blocks"]
                   and len(reasons) >= spec["min_reasons"] and short is not None and short > 0)
        match_b = (early_weak and progress is not None and progress >= spec["move_atr_boundary"]
                   and momentum is not None and isfinite(momentum) and momentum >= spec["momentum_min"])
        favorable = (self.fills > 0 and not self.blocks and progress is not None
                     and 0 <= progress < spec["move_atr_boundary"])
        row = dict(entry_decision_id=meta["entry_decision_id"], engine_tick=tick,
                   timestamp=now.isoformat(), price=price, apple_ordinal=self.apples+1,
                   session_ordinal=self.fills+1, blocks_75s=len(self.blocks),
                   distinct_blocks_75s=len(reasons), reasons_75s="|".join(reasons),
                   move_10s=short, move_30s=recent, entry_atr=atr, move_30s_atr=progress,
                   momentum_quality=momentum, efficiency_180s=efficiency,
                   efficiency_status=protection["recovery_efficiency_180s_status"],
                   favorable=favorable, high_quality=favorable and valid and efficiency >= spec["high_efficiency_min"],
                   match_a=match_a, match_b=match_b)
        row["veto"] = veto(row, spec)
        return row


def screen(data, source, book, spec):
    """Read all prior protected permissions, including unfilled ones, before any reuse."""
    entries = {r["entry_decision_id"]: r for r in data["entry_sizing"]}
    apples = [r for r in entries.values() if r["entry_rule"] == e1.APPLE]
    # This E1 population has a fill for every permission. Refuse reuse on
    # missing evidence rather than silently treating an unfilled BUY as clear.
    inputs = archive.decision_inputs(book, apples)
    if apples:
        times, prices, _ = archive.read_tape(Path(source["path"]), data["sessions"][0])
    history, rows = History(spec), []
    last = 0
    for d in data["decisions"]:
        tick, key = d["engine_tick"], d["entry_decision_id"]
        if tick <= last or d["allowed"] != d["executed"] or (key in entries) != d["executed"]:
            raise ValueError(f"Ambiguous E1 decision at tick {tick}")
        last = tick
        apple = d["entry_rule"] == e1.APPLE
        now = datetime.fromisoformat(d["timestamp"])
        if not d["executed"]:
            if apple:
                history.blocked(now, d["reason"])
            continue
        entry = entries.pop(key)
        if entry["entry_tick"] != tick or entry["entry_rule"] != d["entry_rule"]:
            raise ValueError("Entry tick or selected rule mismatch")
        if apple:
            if times[tick-1] != now or prices[tick-1] != entry["entry_price"]:
                raise ValueError("Archived APPLE tick does not align with its tape")
            # Only the last 30 seconds and the preceding anchor are needed.
            start = tick-1
            while start > 0 and times[start] > now - timedelta(seconds=30):
                start -= 1
            quotes = list(zip(times[start:tick], prices[start:tick]))
            row = history.observe(tick, inputs.pop(key), quotes)
            if row["efficiency_180s"] != d["efficiency_180s"]:
                raise ValueError("E1 recovery evidence mismatch")
            rows.append(row)
        history.filled(apple)
    if entries or inputs:
        raise ValueError("Unmatched E1 entries")
    return rows


def install(trader):
    """Wrap only this offline permission instance, downstream of E1's protections."""
    cfg = trader.config
    if (cfg["run_profile"], cfg["execution"]["kind"], cfg["capital"]["kind"],
            cfg["data_source"]["kind"], cfg["file_apple_protection"]) != (
            "FILE_PAPER", "PAPER", "DUMMY", "FILE", True):
        raise ValueError("E2.3 is restricted to protected FILE_PAPER")
    engine = trader.strategy.entry_permission_engine
    manager = trader.position_manager
    original = engine.evaluate_entry
    history = History(cfg["gate_e23"])
    seen = set()
    trader.e23_rows, trader.e23_error = [], None

    def evaluate(*args, **kwargs):
        try:
            decision = original(*args, **kwargs)
            meta = decision.telemetry
            if meta.get("matched_entry_rule_id") != e1.APPLE:
                return decision
            ledger = manager.paper_entries
            if len(ledger) != history.fills:
                for entry in list(ledger.values())[history.fills:]:
                    history.filled(entry["entry_decision_id"] in seen)
            now = engine.last_context.timestamp
            if not decision.allowed:
                history.blocked(now, decision.reason)
                return decision
            window = kwargs["market_window"]
            tick = trader._engine_tick_count + 1  # The E1 funnel uses this ordinal.
            if window.last != now or tick != trader.source.file_simulator.index:
                raise ValueError("Unaligned E2.3 decision window")
            row = history.observe(tick, meta, list(window.quotes))
            trader.e23_rows.append(row)
            seen.add(row["entry_decision_id"])
            reason = row["veto"]
            if not reason:
                return decision
            return engine._decision(
                allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                reason=BLOCK + reason, size_scalar=0.0,
                telemetry=dict(meta, permission_source="AVOID_RULE", final_action="BLOCK",
                               final_scalar=0.0, avoid_action="BLOCK", avoid_rule_ids=[reason],
                               avoid_reasons=[reason]))
        except Exception as exc:
            trader.e23_error = exc
            raise

    engine.evaluate_entry = evaluate
