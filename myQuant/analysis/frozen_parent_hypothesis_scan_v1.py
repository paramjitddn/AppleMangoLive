"""Descriptive broad-parent hypothesis scan for noRulesBase.

This script deliberately does not project a changed strategy path. It filters
completed unrestricted positions only to create a serial-replay test queue under
FROZEN_PARENT_HYPOTHESIS_PROTOCOL_V1.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from itertools import product
from pathlib import Path
import json
import math

import numpy as np
import pandas as pd


PROTOCOL_VERSION = "FROZEN_PARENT_HYPOTHESIS_V1"
ROOT = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase"
)
RAW = ROOT / "forward_test_raw_20260719_221746.xlsx"
OUTPUT_DIR = Path("analysis/frozen_parent_hypothesis_v1")

MIN_N = 300
MIN_FILES = 45
MAX_COVERAGE = 0.45
QUANTILE_STEP = 0.05


@dataclass(frozen=True)
class MetricSpec:
    source: str
    runtime: str
    family: str
    step: float


METRICS = (
    MetricSpec("entry_atr_slope_num", "entry_atr_slope", "trend", 0.005),
    MetricSpec("entry_ema_gap_signed_num", "entry_ema_gap_signed", "trend", 0.025),
    MetricSpec("momentum_delta_last3", "momentum_delta_last3", "trend", 10.0),
    MetricSpec("ema_gap_slope_points", "ema_gap_slope_points", "trend", 0.02),
    MetricSpec("green_ticks", "green_ticks", "state", 1.0),
    MetricSpec("atr", "entry_atr", "volatility", 0.05),
    MetricSpec("adverse_recent_velocity", "adverse_recent_velocity", "adverse", 5.0),
    MetricSpec(
        "adverse_per_minute_last10", "adverse_per_minute_last10", "adverse", 5.0
    ),
    MetricSpec(
        "adverse_points_recent_high", "adverse_points_recent_high", "distance", 0.5
    ),
    MetricSpec(
        "adverse_points_session_high", "adverse_points_session_high", "distance", 5.0
    ),
    MetricSpec("entry_time_seconds", "entry_time", "time", 900.0),
)

POSITION_COLUMNS = (
    "source_file",
    "position_id",
    "entry_decision_id",
    "entry_time",
    "side",
    "terminal_class",
    "tp1_rows",
    "position_net_pnl",
    "term_signed_points_used",
)


def finite(value: float | int | None) -> float | None:
    if value is None or not np.isfinite(value):
        return None
    return float(value)


def profit_factor(values: pd.Series) -> float:
    values = pd.to_numeric(values, errors="coerce").dropna()
    gains = float(values[values > 0].sum())
    losses = float(-values[values < 0].sum())
    return gains / losses if losses else math.inf


def rounded(value: float, step: float) -> float:
    return float(round(round(float(value) / step) * step, 12))


def read_dataset() -> pd.DataFrame:
    position_header = pd.read_excel(RAW, sheet_name="AllPositions", nrows=0).columns
    entry_header = pd.read_excel(RAW, sheet_name="EntryAnalysis", nrows=0).columns
    position_use = [column for column in POSITION_COLUMNS if column in position_header]
    positions = pd.read_excel(RAW, sheet_name="AllPositions", usecols=position_use)

    metric_sources = [metric.source for metric in METRICS]
    entry_use = ["entry_decision_id"] + [
        column for column in metric_sources if column in entry_header
    ]
    entries = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=entry_use)
    if entries["entry_decision_id"].duplicated().any():
        raise ValueError("EntryAnalysis entry_decision_id is not unique")
    if positions["entry_decision_id"].duplicated().any():
        raise ValueError("AllPositions entry_decision_id is not unique")

    existing = set(positions.columns)
    missing_metric_sources = [column for column in metric_sources if column not in existing]
    merge_columns = ["entry_decision_id"] + missing_metric_sources
    data = positions.merge(
        entries[merge_columns], on="entry_decision_id", how="left", validate="one_to_one"
    )
    data["entry_time"] = pd.to_datetime(data["entry_time"], errors="coerce")
    data["month"] = data["entry_time"].dt.to_period("M").astype(str)
    data["points"] = pd.to_numeric(data["term_signed_points_used"], errors="coerce")
    data["rupee_pnl"] = pd.to_numeric(data["position_net_pnl"], errors="coerce")
    data["large_loss"] = data["points"].le(-5.0)
    data["standalone_bsl"] = (
        data["terminal_class"].fillna("").astype(str).str.upper().eq("BSL")
        & pd.to_numeric(data["tp1_rows"], errors="coerce").fillna(0).eq(0)
    )
    data = data[data["points"].notna()].copy()
    return data


def range_mask(data: pd.DataFrame, metric: str, low: float, high: float) -> pd.Series:
    values = pd.to_numeric(data[metric], errors="coerce")
    return values.ge(low) & values.lt(high)


def summarize(data: pd.DataFrame, mask: pd.Series) -> dict:
    sample = data.loc[mask].copy()
    points = sample["points"]
    n = int(len(sample))
    gross_win = float(points[points > 0].sum())
    gross_loss = float(-points[points < 0].sum())
    monthly = sample.groupby("month", observed=True)["points"].agg(["size", "sum"])
    file_points = sample.groupby("source_file", observed=True)["points"].sum()
    side_points = sample.groupby(sample["side"].fillna("MISSING"), observed=True)[
        "points"
    ].sum()
    upper_tail = float(points[points >= 5.0].sum())
    lower_tail = float(-points[points <= -5.0].sum())
    return {
        "n": n,
        "coverage_pct": 100.0 * n / len(data),
        "files": int(sample["source_file"].nunique()),
        "months": int(sample["month"].nunique()),
        "gross_win_points": gross_win,
        "gross_loss_points": gross_loss,
        "net_points": float(points.sum()),
        "avg_points": float(points.mean()),
        "points_pf": finite(profit_factor(points)),
        "win_pct": 100.0 * float(points.gt(0).mean()),
        "skew": finite(points.skew()),
        "large_loss_n": int(sample["large_loss"].sum()),
        "large_loss_pct": 100.0 * float(sample["large_loss"].mean()),
        "standalone_bsl_n": int(sample["standalone_bsl"].sum()),
        "standalone_bsl_pct": 100.0 * float(sample["standalone_bsl"].mean()),
        "positive_tail_points": upper_tail,
        "large_loss_tail_points": lower_tail,
        "tail_balance": finite(upper_tail / lower_tail) if lower_tail else None,
        "positive_months": int(monthly["sum"].gt(0).sum()),
        "month_n": {str(k): int(v) for k, v in monthly["size"].items()},
        "month_points": {str(k): float(v) for k, v in monthly["sum"].items()},
        "positive_file_pct": 100.0 * float(file_points.gt(0).mean()),
        "worst_file_points": float(file_points.min()),
        "best_file_points": float(file_points.max()),
        "worst_loo_points": float(points.sum() - file_points.max()),
        "side_points": {str(k): float(v) for k, v in side_points.items()},
        "gross_win_rupees_context": float(sample.loc[sample.rupee_pnl > 0, "rupee_pnl"].sum()),
        "gross_loss_rupees_context": float(-sample.loc[sample.rupee_pnl < 0, "rupee_pnl"].sum()),
        "net_rupees_context": float(sample["rupee_pnl"].sum()),
    }


def endpoints(data: pd.DataFrame, spec: MetricSpec) -> list[float]:
    values = pd.to_numeric(data[spec.source], errors="coerce").dropna()
    qs = np.arange(0.0, 1.0 + QUANTILE_STEP / 2, QUANTILE_STEP)
    points = {rounded(value, spec.step) for value in values.quantile(qs).tolist()}
    points.add(rounded(0.0, spec.step))
    if spec.source == "entry_time_seconds":
        points.update({33300.0, 36000.0, 39600.0, 43200.0, 46800.0, 50400.0, 54000.0, 55800.0})
    return sorted(points)


def perturbation_stability(
    data: pd.DataFrame, spec: MetricSpec, low: float, high: float
) -> dict:
    variants = []
    for low_shift in (-spec.step, 0.0, spec.step):
        for high_shift in (-spec.step, 0.0, spec.step):
            p_low = low + low_shift
            p_high = high + high_shift
            if p_high <= p_low:
                continue
            stats = summarize(data, range_mask(data, spec.source, p_low, p_high))
            passes = (
                stats["n"] >= MIN_N
                and stats["files"] >= MIN_FILES
                and stats["months"] == data["month"].nunique()
                and stats["points_pf"] is not None
                and stats["points_pf"] >= 0.90
            )
            variants.append(
                {
                    "low": p_low,
                    "high": p_high,
                    "n": stats["n"],
                    "net_points": stats["net_points"],
                    "points_pf": stats["points_pf"],
                    "passes": passes,
                }
            )
    return {
        "passing": int(sum(item["passes"] for item in variants)),
        "total": len(variants),
        "min_net_points": min(item["net_points"] for item in variants),
        "min_points_pf": min(item["points_pf"] or 0.0 for item in variants),
    }


def single_metric_candidates(data: pd.DataFrame) -> list[dict]:
    candidates: list[dict] = []
    month_count = data["month"].nunique()
    for spec in METRICS:
        metric_endpoints = endpoints(data, spec)
        metric_rows = []
        for low, high in combinations(metric_endpoints, 2):
            stats = summarize(data, range_mask(data, spec.source, low, high))
            if stats["n"] < MIN_N or stats["coverage_pct"] > MAX_COVERAGE * 100:
                continue
            if stats["files"] < MIN_FILES or stats["months"] < month_count:
                continue
            if min(stats["month_n"].values()) < 40:
                continue
            if stats["points_pf"] is None or stats["points_pf"] < 0.85:
                continue
            stats.update(
                {
                    "kind": "single",
                    "metric": spec.runtime,
                    "source_metric": spec.source,
                    "family": spec.family,
                    "low": low,
                    "high": high,
                    "condition": f"{spec.runtime} [{low:g},{high:g})",
                }
            )
            # Rank is descriptive: potential first, downside and instability second.
            stats["descriptive_score"] = (
                0.45 * math.log1p(stats["gross_win_points"])
                + 1.20 * math.log(max(stats["points_pf"], 0.01))
                + 0.18 * stats["positive_months"]
                + 0.006 * stats["positive_file_pct"]
                - 0.020 * stats["large_loss_pct"]
                - 0.015 * stats["standalone_bsl_pct"]
            )
            metric_rows.append(stats)
        metric_rows.sort(key=lambda row: row["descriptive_score"], reverse=True)
        for row in metric_rows[:8]:
            row["boundary_stability"] = perturbation_stability(
                data, spec, row["low"], row["high"]
            )
            candidates.append(row)
    candidates.sort(
        key=lambda row: (
            row["boundary_stability"]["passing"] / row["boundary_stability"]["total"],
            row["descriptive_score"],
        ),
        reverse=True,
    )
    return candidates


def two_metric_candidates(data: pd.DataFrame, singles: list[dict]) -> list[dict]:
    # Limit combinatorics while preserving several broad alternatives per metric.
    by_metric: dict[str, list[dict]] = {}
    for row in singles:
        by_metric.setdefault(row["source_metric"], []).append(row)
    seeds = [row for rows in by_metric.values() for row in rows[:4]]
    candidates = []
    month_count = data["month"].nunique()
    for left, right in combinations(seeds, 2):
        if left["family"] == right["family"]:
            continue
        mask = range_mask(data, left["source_metric"], left["low"], left["high"])
        mask &= range_mask(data, right["source_metric"], right["low"], right["high"])
        stats = summarize(data, mask)
        if stats["n"] < MIN_N or stats["files"] < MIN_FILES:
            continue
        if stats["months"] < month_count or min(stats["month_n"].values()) < 40:
            continue
        if stats["points_pf"] is None or stats["points_pf"] < 0.85:
            continue
        conditions = [left["condition"], right["condition"]]
        stats.update(
            {
                "kind": "two_metric",
                "conditions": conditions,
                "condition": " AND ".join(conditions),
                "metrics": [left["metric"], right["metric"]],
                "source_metrics": [left["source_metric"], right["source_metric"]],
                "families": [left["family"], right["family"]],
                "components": [
                    {
                        "metric": left["metric"],
                        "source_metric": left["source_metric"],
                        "family": left["family"],
                        "low": left["low"],
                        "high": left["high"],
                        "step": next(
                            spec.step for spec in METRICS if spec.source == left["source_metric"]
                        ),
                    },
                    {
                        "metric": right["metric"],
                        "source_metric": right["source_metric"],
                        "family": right["family"],
                        "low": right["low"],
                        "high": right["high"],
                        "step": next(
                            spec.step for spec in METRICS if spec.source == right["source_metric"]
                        ),
                    },
                ],
            }
        )
        stats["descriptive_score"] = (
            0.50 * math.log1p(stats["gross_win_points"])
            + 1.35 * math.log(max(stats["points_pf"], 0.01))
            + 0.20 * stats["positive_months"]
            + 0.006 * stats["positive_file_pct"]
            - 0.022 * stats["large_loss_pct"]
            - 0.018 * stats["standalone_bsl_pct"]
        )
        candidates.append(stats)
    candidates.sort(key=lambda row: row["descriptive_score"], reverse=True)
    return candidates


def loss_separability(data: pd.DataFrame, parent: dict) -> dict | None:
    mask = pd.Series(True, index=data.index)
    excluded_sources: set[str] = set()
    if parent["kind"] == "single":
        mask &= range_mask(data, parent["source_metric"], parent["low"], parent["high"])
        excluded_sources.add(parent["source_metric"])
    else:
        for component in parent["components"]:
            source = component["source_metric"]
            mask &= range_mask(data, source, component["low"], component["high"])
            excluded_sources.add(source)
    sample = data.loc[mask]
    total_loss = float(-sample.loc[sample.points < 0, "points"].sum())
    total_win = float(sample.loc[sample.points > 0, "points"].sum())
    if total_loss <= 0 or total_win <= 0:
        return None

    best = None
    for spec in METRICS:
        if spec.source in excluded_sources:
            continue
        values = pd.to_numeric(sample[spec.source], errors="coerce")
        valid = values.notna()
        if valid.sum() < MIN_N:
            continue
        cut_points = sorted(
            {
                rounded(value, spec.step)
                for value in values[valid].quantile([0.10, 0.20, 0.30, 0.70, 0.80, 0.90])
            }
        )
        for threshold in cut_points:
            for direction in ("below", "above"):
                avoid = valid & (values.lt(threshold) if direction == "below" else values.ge(threshold))
                avoid_n = int(avoid.sum())
                if avoid_n < 30 or avoid_n > 0.40 * len(sample):
                    continue
                loss_capture = float(-sample.loc[avoid & sample.points.lt(0), "points"].sum()) / total_loss
                win_sacrifice = float(sample.loc[avoid & sample.points.gt(0), "points"].sum()) / total_win
                transaction_reduction = avoid_n / len(sample)
                efficiency = loss_capture - win_sacrifice
                item = {
                    "metric": spec.runtime,
                    "source_metric": spec.source,
                    "direction": direction,
                    "threshold": threshold,
                    "avoid_n": avoid_n,
                    "transaction_reduction_pct": 100.0 * transaction_reduction,
                    "loss_capture_pct": 100.0 * loss_capture,
                    "win_gross_sacrifice_pct": 100.0 * win_sacrifice,
                    "diagnostic_efficiency_pp": 100.0 * efficiency,
                }
                if best is None or item["diagnostic_efficiency_pp"] > best["diagnostic_efficiency_pp"]:
                    best = item
    return best


def two_metric_perturbation_stability(data: pd.DataFrame, parent: dict) -> dict:
    left, right = parent["components"]
    variants = []
    shifts = (-1.0, 0.0, 1.0)
    for ll, lh, rl, rh in product(shifts, repeat=4):
        left_low = left["low"] + ll * left["step"]
        left_high = left["high"] + lh * left["step"]
        right_low = right["low"] + rl * right["step"]
        right_high = right["high"] + rh * right["step"]
        if left_high <= left_low or right_high <= right_low:
            continue
        mask = range_mask(data, left["source_metric"], left_low, left_high)
        mask &= range_mask(data, right["source_metric"], right_low, right_high)
        sample = data.loc[mask]
        pf = finite(profit_factor(sample["points"])) or 0.0
        net = float(sample["points"].sum())
        passes = (
            len(sample) >= MIN_N
            and sample["source_file"].nunique() >= MIN_FILES
            and sample["month"].nunique() == data["month"].nunique()
            and pf >= 0.90
        )
        variants.append(
            {
                "n": int(len(sample)),
                "net_points": net,
                "points_pf": pf,
                "passes": passes,
            }
        )
    return {
        "passing": int(sum(item["passes"] for item in variants)),
        "total": len(variants),
        "min_n": min(item["n"] for item in variants),
        "min_net_points": min(item["net_points"] for item in variants),
        "min_points_pf": min(item["points_pf"] for item in variants),
        "max_net_points": max(item["net_points"] for item in variants),
    }


def select_queue(data: pd.DataFrame, singles: list[dict], doubles: list[dict]) -> list[dict]:
    pool = singles[:40] + doubles[:80]
    for row in pool:
        row["loss_separability_diagnostic"] = loss_separability(data, row)
        sep = row["loss_separability_diagnostic"] or {}
        row["queue_score"] = (
            row["descriptive_score"]
            + 0.010 * sep.get("diagnostic_efficiency_pp", 0.0)
            + 0.10 * (row["positive_months"] == data["month"].nunique())
        )
    pool.sort(key=lambda row: row["queue_score"], reverse=True)

    selected = []
    metric_signatures = set()
    for row in pool:
        signature = tuple(sorted(row.get("metrics", [row.get("metric")])))
        if signature in metric_signatures:
            continue
        if row["positive_months"] < 2:
            continue
        if row["points_pf"] is None or row["points_pf"] < 0.90:
            continue
        if row["kind"] == "two_metric":
            row["boundary_stability"] = two_metric_perturbation_stability(data, row)
        selected.append(row)
        metric_signatures.add(signature)
        if len(selected) >= 12:
            break
    return selected


def compact_frame(rows: list[dict]) -> pd.DataFrame:
    records = []
    for rank, row in enumerate(rows, start=1):
        sep = row.get("loss_separability_diagnostic") or {}
        stability = row.get("boundary_stability") or {}
        records.append(
            {
                "rank": rank,
                "kind": row["kind"],
                "condition": row["condition"],
                "n_descriptive_only": row["n"],
                "files": row["files"],
                "gross_win_points": row["gross_win_points"],
                "gross_loss_points": row["gross_loss_points"],
                "net_points": row["net_points"],
                "points_pf": row["points_pf"],
                "large_loss_pct": row["large_loss_pct"],
                "standalone_bsl_pct": row["standalone_bsl_pct"],
                "positive_months": row["positive_months"],
                "month_points": json.dumps(row["month_points"], sort_keys=True),
                "positive_file_pct": row["positive_file_pct"],
                "skew": row["skew"],
                "tail_balance": row["tail_balance"],
                "diagnostic_loss_slice": (
                    f"{sep.get('metric')} {sep.get('direction')} {sep.get('threshold')}"
                    if sep
                    else ""
                ),
                "diagnostic_loss_capture_pct": sep.get("loss_capture_pct"),
                "diagnostic_win_sacrifice_pct": sep.get("win_gross_sacrifice_pct"),
                "boundary_variants_passing": stability.get("passing"),
                "boundary_variants_total": stability.get("total"),
                "boundary_min_net_points": stability.get("min_net_points"),
                "boundary_min_points_pf": stability.get("min_points_pf"),
                "status": "SERIAL_REPLAY_REQUIRED",
            }
        )
    return pd.DataFrame(records)


def main() -> None:
    data = read_dataset()
    singles = single_metric_candidates(data)
    doubles = two_metric_candidates(data, singles)
    queue = select_queue(data, singles, doubles)
    baseline = summarize(data, pd.Series(True, index=data.index))

    result = {
        "protocol_version": PROTOCOL_VERSION,
        "interpretation": "DESCRIPTIVE_HYPOTHESES_ONLY_NOT_PROJECTED_PERFORMANCE",
        "source": str(RAW),
        "rows": len(data),
        "source_files": int(data["source_file"].nunique()),
        "date_min": data["entry_time"].min().isoformat(),
        "date_max": data["entry_time"].max().isoformat(),
        "months": sorted(data["month"].unique().tolist()),
        "baseline": baseline,
        "candidate_counts": {"single": len(singles), "two_metric": len(doubles)},
        "single_metric_shortlist": singles[:25],
        "two_metric_shortlist": doubles[:50],
        "replay_queue": queue,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "parent_hypotheses.json").write_text(
        json.dumps(result, indent=2, allow_nan=False), encoding="utf-8"
    )
    compact_frame(queue).to_csv(OUTPUT_DIR / "parent_replay_queue.csv", index=False)
    compact_frame(singles[:25]).to_csv(
        OUTPUT_DIR / "single_metric_shortlist.csv", index=False
    )
    compact_frame(doubles[:50]).to_csv(
        OUTPUT_DIR / "two_metric_shortlist.csv", index=False
    )
    pd.DataFrame(
        [
            {
                "metric": spec.runtime,
                "source_metric": spec.source,
                "family": spec.family,
                "natural_step": spec.step,
                "non_missing": int(pd.to_numeric(data[spec.source], errors="coerce").notna().sum()),
            }
            for spec in METRICS
        ]
    ).to_csv(OUTPUT_DIR / "metric_audit.csv", index=False)

    print(json.dumps({key: result[key] for key in (
        "protocol_version", "interpretation", "rows", "source_files", "date_min", "date_max", "months", "candidate_counts"
    )}, indent=2))
    print("\nBASELINE")
    print(json.dumps(baseline, indent=2, allow_nan=False))
    print("\nREPLAY QUEUE")
    print(compact_frame(queue).to_string(index=False))


if __name__ == "__main__":
    main()
