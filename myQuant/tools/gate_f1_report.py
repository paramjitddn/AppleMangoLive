"""Gate F1 reporting. Read settled sessions only, never consulted by a trading decision."""
from collections import defaultdict
import csv
from math import ceil, fsum, isclose
from pathlib import Path
from statistics import median
from zipfile import ZIP_DEFLATED, ZipFile

from myQuant.tools import gate_e1 as e1, gate_e23 as e23
from myQuant.tools.gate_e1 import batch, review

REFERENCE, ZERO, FUNDED = POLICIES = ("E1_REFERENCE", "F1_Z0", "F1_Z100")
PAIRS = ((REFERENCE, ZERO), (ZERO, FUNDED), (REFERENCE, FUNDED))
# Optional pre-existing cohort labels. Never use E2.3 outcomes for either sizing or settlement.
LABEL_HASH = "2f8352dc25d5970d669c58e9358b438101d40dd6c30460a75047492ed791f6a4"


def label_source(base):
    path = (base.parent.parent / "GateE23" / "20261218_074019_805457" /
            "E23_REFERENCE" / "Analysis" / "position_points.csv")
    if path.is_file() and batch.file_hash(path) == LABEL_HASH:
        return dict(path=str(path), sha256=LABEL_HASH)
    print("E2.3 reference labels unavailable. E1 positions will be labelled UNZONED.")
    return None


def labels(manifest):
    source = manifest["labels"]
    if not source:
        return {}
    path = Path(source["path"])
    if batch.file_hash(path) != LABEL_HASH:
        raise ValueError("E2.3 reference labels changed")
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {(int(p["recording"]), p["position_id"]): p for p in csv.DictReader(f)}


def baseline_zone(p, tag, policy):
    if not tag:
        return "UNZONED"
    if (int(tag["entry_tick"]) != p["entry_tick"] or tag["entry_rule"] != (p["entry_rule"] or "")
            or float(tag["entry_price"]) != p["entry_price"] or int(tag["quantity"]) != p["quantity"]):
        raise ValueError("E2.3 reference label did not match E1")
    if p["first_trade"]:
        return "FIRST"
    rule = p["entry_rule"]
    if rule in policy["priority_rules"] or (rule == e1.APPLE and tag["high_quality"] == "True"):
        return "A"
    if rule in policy["reduced_rules"] or (rule == e1.APPLE and tag["favorable"] == "False"):
        return "C"
    return "B"


def load_case(root, case, manifest, reference_data):
    tables = defaultdict(list)
    tags = labels(manifest) if case == REFERENCE else {}
    for n, src in enumerate(manifest["sources"], 1):
        data = (reference_data(n, src) if case == REFERENCE else
                review.read(review.checkpoint(root, case, n)))
        common = dict(recording=n, side=src["side"], source_file=Path(src["path"]).name)
        for key, rows in data.items():
            tables[key].extend(dict(row, **common, policy=case) for row in rows)
        s = tables["sessions"][-1]
        s.update(origin="E1_PROTECTION" if case == REFERENCE else "replay",
                 funded_capital=300000+manifest["cases"].get(case, 0),
                 zone_skips=sum(d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT" for d in data["decisions"]))
        total = peak = dd = 0.
        for leg in data["exit_legs"]:
            total += leg["net_pnl"]
            peak = max(peak, total)
            dd = max(dd, peak-total)
        s["realized_drawdown"] = dd
        s["return_pct"] = s["net_pnl"]*100/s["funded_capital"]
    points = e1.summaries(tables)["position_points"]
    for p in points:
        key = (p["recording"], p["position_id"])
        if case == REFERENCE:
            p["zone"] = baseline_zone(p, tags[key] if tags else None, manifest["zone_policy"])
            p["zone_reserve_used"] = 0.
        p["high_quality_apple"] = p["zone"] == "A" and p["entry_rule"] == e1.APPLE
        p["fees"] = p["fee_points"]*p["quantity"]
        p["gross_pnl"] = p["gross_points"]*p["quantity"]
    tables["position_points"] = points
    return tables


def performance(rows):
    premium = fsum(p["premium"] for p in rows)
    net = fsum(p["net_pnl"] for p in rows)
    return dict(e23.totals(rows), lots=sum(p["final_lots"] for p in rows),
                gross_pnl=fsum(p["gross_pnl"] for p in rows), fees=fsum(p["fees"] for p in rows),
                winning_pnl=fsum(max(0, p["net_pnl"]) for p in rows),
                losing_pnl=fsum(min(0, p["net_pnl"]) for p in rows),
                worst_trade=min((p["net_pnl"] for p in rows), default=None),
                premium_turnover=premium, net_per_lakh_turnover=net*100000/premium if premium else None,
                high_quality_apple=sum(p["high_quality_apple"] for p in rows),
                reserve_trades=sum(p["zone_reserve_used"] > 0 for p in rows))


def reserve_stats(rows):
    eligible = [p for p in rows if p["zone"] == "A"]
    uses = sorted(p["zone_reserve_used"] for p in eligible if p["zone_reserve_used"] > 0)
    return dict(eligible=len(eligible), deployed=len(uses),
                additional_lots=sum(max(0, p["final_lots"]-p["ordinary_lots"]) for p in eligible),
                average_used=fsum(uses)/len(uses) if uses else 0, median_used=median(uses) if uses else 0,
                p90_used=uses[ceil(.9*len(uses))-1] if uses else 0, peak_used=max(uses, default=0),
                above_50000=sum(u > 50000 for u in uses), above_75000=sum(u > 75000 for u in uses))


def position_index(rows):
    result = {(p["recording"], p["entry_tick"], p["entry_rule"], p["entry_price"]): p for p in rows}
    if len(result) != len(rows):
        raise ValueError("Ambiguous position matching key")
    return result


def match(before, after, left, right):
    a, b = position_index(before), position_index(after)
    rows = []
    for key in sorted(a.keys() | b.keys(), key=lambda k: (k[0], k[1], str(k[2]), k[3])):
        ref, new = a.get(key, {}), b.get(key, {})
        p = ref or new
        status = ("added" if not ref else "missing" if not new else
                  "resized" if ref["quantity"] != new["quantity"] else "same_size")
        r = dict(reference=left, policy=right, recording=key[0], entry_tick=key[1], entry_rule=key[2],
                 entry_price=key[3], side=p["side"], source_file=p["source_file"], status=status,
                 changed_exit=bool(ref and new and any(ref[k] != new[k] for k in ("final_reason","final_time"))),
                 slow_retained=bool(ref.get("slow_tp2") and new.get("slow_tp2")),
                 high_quality_retained=bool(ref.get("high_quality_apple") and new))
        for field in ("entry_time", "zone", "final_lots", "quantity", "final_time", "final_reason",
                      "gross_points", "net_points", "gross_pnl", "fees", "net_pnl", "slow_tp2",
                      "high_quality_apple", "material_loss", "zone_reserve_used"):
            r["before_"+field], r["after_"+field] = ref.get(field), new.get(field)
        for field in ("final_lots", "gross_points", "net_points", "gross_pnl", "fees", "net_pnl"):
            r["delta_"+field] = new.get(field, 0)-ref.get(field, 0)
        rows.append(r)
    return rows


def comparisons(cases):
    out = defaultdict(list)
    for name, table in cases.items():
        for side in ("ALL", "CE", "PE"):
            sessions = [s for s in table["sessions"] if side == "ALL" or s["side"] == side]
            if not sessions:
                continue
            rows = [p for p in table["position_points"] if side == "ALL" or p["side"] == side]
            costs = sorted(s["net_pnl"] for s in sessions)
            out["overall"].append(dict(policy=name, side=side, recordings=len(sessions),
                funded_capital=sessions[0]["funded_capital"], profitable_sessions=sum(x > 0 for x in costs),
                worst_session=costs[0], worst_five_sum=fsum(costs[:5]), excluding_best_five=fsum(costs[:-5]),
                worst_realized_drawdown=max(s["realized_drawdown"] for s in sessions),
                daily_pauses=sum(bool(s["daily_paused"]) for s in sessions),
                zone_skips=sum(s["zone_skips"] for s in sessions), **performance(rows)))
            for key, target in (("zone","zone_performance"), ("entry_rule","rule_performance")):
                groups = defaultdict(list)
                for p in rows:
                    groups[p["zone"], p[key]].append(p)
                for (zone, rule), group in groups.items():
                    out[target].append(dict(policy=name, side=side, zone=zone,
                        entry_rule=rule if key == "entry_rule" else "ALL", **performance(group)))
            if name == FUNDED:
                out["reserve_utilization"].append(dict(side=side, entry_rule="ALL", **reserve_stats(rows)))
                for rule in sorted({p["entry_rule"] for p in rows if p["zone"] == "A"}):
                    out["reserve_utilization"].append(dict(side=side, entry_rule=rule,
                        **reserve_stats([p for p in rows if p["entry_rule"] == rule])))
        # Audit has already rejected any incomplete session. Retain the tightest
        # observed margins so the reader can see how close each case came.
        for s in table["sessions"]:
            positions = [p for p in table["position_points"] if p["recording"] == s["recording"]]
            headroom = [min(p["daily_remaining"], p["per_trade_budget"],
                            p.get("zone_risk_budget", p["per_trade_budget"]))
                        - p.get("sizing_loss", p["estimated_bsl_loss"]) for p in positions]
            out["validation"].append(dict(policy=name, recording=s["recording"], side=s["side"],
                source_file=s["source_file"], origin=s["origin"], ticks=s["ticks"],
                config_hash=s["config_hash"], workbook_sha256=s["workbook_sha256"],
                positions=len(positions), first_lots=positions[0]["final_lots"] if positions else None,
                sizing_points=12 if name == REFERENCE else 13, daily_limit=s["daily_limit"],
                minimum_risk_headroom=min(headroom, default=None),
                peak_reserve_used=max((p["zone_reserve_used"] for p in positions), default=0),
                daily_remaining_end=s["daily_remaining_end"], status="verified"))
    for left, right in PAIRS:
        ref, new = cases[left], cases[right]
        rows = match(ref["position_points"], new["position_points"], left, right)
        out["matched_positions"].extend(rows)
        out["replacement_entries"].extend(r for r in rows if r["status"] in ("added","missing"))
        groups = defaultdict(list)
        for r in rows:
            groups[r["after_zone"] or r["before_zone"], r["entry_rule"]].append(r)
        for (zone, rule), group in groups.items():
            out["allocation_changes"].append(dict(reference=left, policy=right, zone=zone,
                entry_rule=rule, positions=len(group), increased=sum(r["delta_final_lots"] > 0 for r in group),
                decreased=sum(r["delta_final_lots"] < 0 for r in group),
                positive_delta=fsum(max(0,r["delta_net_pnl"]) for r in group),
                negative_delta=fsum(min(0,r["delta_net_pnl"]) for r in group),
                delta_fees=fsum(r["delta_fees"] for r in group),
                delta_net_pnl=fsum(r["delta_net_pnl"] for r in group)))
        paired = []
        for a, b in zip(ref["sessions"], new["sessions"], strict=True):
            if (a["source_sha256"], a["ticks"]) != (b["source_sha256"], b["ticks"]):
                raise ValueError("Cannot pair different recordings or replay lengths")
            delta = b["net_pnl"]-a["net_pnl"]
            if not isclose(fsum(r["delta_net_pnl"] for r in rows if r["recording"] == a["recording"]),
                           delta, abs_tol=1e-5):
                raise ValueError("Matched position P&L does not reconcile")
            paired.append(dict(reference=left, policy=right, recording=a["recording"], side=a["side"],
                source_file=a["source_file"], before_pnl=a["net_pnl"], after_pnl=b["net_pnl"],
                delta_net_pnl=delta, before_drawdown=a["realized_drawdown"], after_drawdown=b["realized_drawdown"],
                before_entries=a["accepted_entries"], after_entries=b["accepted_entries"]))
        out["session_risk"].extend(paired)
        for side in ("ALL", "CE", "PE"):
            group = [r for r in rows if side == "ALL" or r["side"] == side]
            deltas = sorted(p["delta_net_pnl"] for p in paired if side == "ALL" or p["side"] == side)
            if deltas:
                out["comparison"].append(dict(reference=left, policy=right, side=side,
                    delta_net_pnl=fsum(deltas), delta_net_points=fsum(r["delta_net_points"] for r in group),
                    delta_fees=fsum(r["delta_fees"] for r in group),
                    change_in_winning_pnl=fsum(max(0, r["after_net_pnl"] or 0)
                                               - max(0, r["before_net_pnl"] or 0) for r in group),
                    losses_saved=fsum(min(0, r["after_net_pnl"] or 0)
                                      - min(0, r["before_net_pnl"] or 0) for r in group),
                    better=sum(x > 1e-5 for x in deltas), worse=sum(x < -1e-5 for x in deltas),
                    worst_delta=deltas[0], excluding_best_five_deltas=fsum(deltas[:-5]),
                    slow_retained=sum(r["slow_retained"] for r in group),
                    slow_lost=sum(bool(r["before_slow_tp2"]) and not r["slow_retained"] for r in group),
                    high_quality_retained=sum(r["high_quality_retained"] for r in group),
                    resized=sum(r["status"]=="resized" for r in group),
                    added=sum(r["status"]=="added" for r in group),
                    missing=sum(r["status"]=="missing" for r in group)))
    return out


def package(root, manifest, reference_data, archive):
    target = root / archive
    pending = target.with_suffix(".tmp")
    with ZipFile(pending, "w", ZIP_DEFLATED) as zipfile:
        def save(folder, name, rows):
            folder.mkdir(exist_ok=True, parents=True)
            path = folder / (name+".csv")
            columns = list(rows[0]) if rows else ["recording", "policy", "source_file"]
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=columns)
                writer.writeheader()
                writer.writerows(rows)
            zipfile.write(path, path.relative_to(root).as_posix())

        zipfile.write(root/"plan.json", "plan.json")
        cases = {}
        for name in POLICIES:
            tables = load_case(root, name, manifest, reference_data)
            for key, rows in tables.items():
                save(root/name/"Analysis", key, rows)
            cases[name] = {k: tables[k] for k in ("sessions", "position_points")}
        for key, rows in comparisons(cases).items():
            save(root/"comparison", key, rows)
    pending.replace(target)
    print(f"Share this file: {target}")
