from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd


BASE_RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")
PARENT_POS = Path(__file__).resolve().parent / "parent1_analysis" / "positions.csv"
OUT = Path(__file__).resolve().parent / "parent1_count_drift"
OUT.mkdir(parents=True, exist_ok=True)


def key_from_name(value: str) -> str:
    name = Path(str(value)).name
    prefix = re.split(r"-DataFile-", name, flags=re.I)[0]
    return re.sub(r"\s+", "", prefix).lower()


base_cols = [
    "source_file", "position_id", "entry_time", "last_exit_time",
    "entry_ema_gap_signed_num", "adverse_points_recent_high",
    "entry_atr_slope_num", "term_signed_points_used",
]
base = pd.read_excel(BASE_RAW, sheet_name="AllPositions", usecols=base_cols)
parent = pd.read_csv(PARENT_POS)

base["key"] = base.source_file.map(key_from_name)
parent["key"] = parent.source_file.map(key_from_name)
base["entry_time"] = pd.to_datetime(base.entry_time, errors="coerce")
base["exit_time"] = pd.to_datetime(base.last_exit_time, errors="coerce")
parent["entry_time"] = pd.to_datetime(parent.entry_time, errors="coerce")
parent["exit_time"] = pd.to_datetime(parent.exit_time, errors="coerce")

base["parent1_match"] = (
    pd.to_numeric(base.entry_ema_gap_signed_num, errors="coerce").ge(.15)
    & pd.to_numeric(base.entry_ema_gap_signed_num, errors="coerce").lt(.525)
    & pd.to_numeric(base.adverse_points_recent_high, errors="coerce").ge(3)
    & pd.to_numeric(base.adverse_points_recent_high, errors="coerce").lt(13)
)

base_keys = set(base.key.unique())
parent_keys = set(parent.key.unique())
shared = sorted(base_keys & parent_keys)

base_shared = base[base.key.isin(shared)].copy()
parent_shared = parent[parent.key.isin(shared)].copy()


def duration_summary(frame: pd.DataFrame):
    seconds = (frame.exit_time - frame.entry_time).dt.total_seconds().dropna()
    return {
        "n": int(len(frame)),
        "median_seconds": float(seconds.median()),
        "mean_seconds": float(seconds.mean()),
        "p90_seconds": float(seconds.quantile(.9)),
    }


# Exact timestamp and base-open-state classification.
class_rows = []
metric_diffs = []
for key in shared:
    b = base_shared[base_shared.key.eq(key)].sort_values("entry_time")
    p = parent_shared[parent_shared.key.eq(key)].sort_values("entry_time")
    exact = {ts: group for ts, group in b.groupby("entry_time")}
    b_starts = b.entry_time.to_numpy(dtype="datetime64[ns]")
    b_ends = b.exit_time.to_numpy(dtype="datetime64[ns]")
    for row in p.itertuples(index=False):
        ts = row.entry_time
        if ts in exact:
            same = exact[ts]
            matched = bool(same.parent1_match.any())
            kind = "exact_base_projected" if matched else "exact_base_unmatched"
            nearest = same.iloc[0]
            metric_diffs.append({
                "key": key,
                "entry_time": ts,
                "kind": kind,
                "base_ema": nearest.entry_ema_gap_signed_num,
                "parent_ema": row.d_entry_ema_gap_signed,
                "base_recent": nearest.adverse_points_recent_high,
                "parent_recent": row.d_adverse_points_recent_high,
                "base_atr_slope": nearest.entry_atr_slope_num,
                "parent_atr_slope": row.d_entry_atr_slope,
            })
        else:
            t64 = np.datetime64(ts)
            active = (b_starts < t64) & (b_ends >= t64)
            kind = "censored_inside_base_position" if active.any() else "base_flat_no_entry"
        class_rows.append({"key": key, "source_file": row.source_file, "entry_time": ts, "classification": kind})

classes = pd.DataFrame(class_rows)
metric_diff_df = pd.DataFrame(metric_diffs)

# Reverse check: classify every base position that matched the Parent1 rule
# against Parent1's executed/open-position path.
reverse_rows = []
for key in shared:
    b = base_shared[base_shared.key.eq(key) & base_shared.parent1_match].sort_values("entry_time")
    p = parent_shared[parent_shared.key.eq(key)].sort_values("entry_time")
    exact_parent = set(p.entry_time)
    p_starts = p.entry_time.to_numpy(dtype="datetime64[ns]")
    p_ends = p.exit_time.to_numpy(dtype="datetime64[ns]")
    for row in b.itertuples(index=False):
        ts = row.entry_time
        if ts in exact_parent:
            kind = "exact_parent_entry"
        else:
            t64 = np.datetime64(ts)
            active = (p_starts < t64) & (p_ends >= t64)
            kind = "censored_inside_parent_position" if active.any() else "parent_flat_no_entry"
        reverse_rows.append({"key": key, "source_file": row.source_file, "entry_time": ts, "classification": kind})

reverse_classes = pd.DataFrame(reverse_rows)

# Idle gap/re-entry cadence in Parent1.
cadence_rows = []
for key, group in parent_shared.groupby("key"):
    group = group.sort_values(["entry_time", "exit_time"]).copy()
    group["previous_exit"] = group.exit_time.shift(1)
    group["idle_seconds"] = (group.entry_time - group.previous_exit).dt.total_seconds()
    cadence_rows.append(group[["key", "source_file", "entry_time", "exit_time", "idle_seconds"]])
cadence = pd.concat(cadence_rows, ignore_index=True)
repeat_idle = cadence.idle_seconds.dropna()

# Per-file count, coverage and duration comparison.
rows = []
for key in sorted(base_keys | parent_keys):
    b = base[base.key.eq(key)]
    p = parent[parent.key.eq(key)]
    rows.append({
        "key": key,
        "in_base": bool(len(b)),
        "in_parent": bool(len(p)),
        "base_positions": int(len(b)),
        "base_projected": int(b.parent1_match.sum()) if len(b) else 0,
        "parent_positions": int(len(p)),
        "ratio_parent_to_projection": float(len(p) / b.parent1_match.sum()) if len(b) and b.parent1_match.sum() else np.nan,
        "base_first_entry": str(b.entry_time.min()) if len(b) else None,
        "base_last_exit": str(b.exit_time.max()) if len(b) else None,
        "parent_first_entry": str(p.entry_time.min()) if len(p) else None,
        "parent_last_exit": str(p.exit_time.max()) if len(p) else None,
        "base_span_minutes": float((b.exit_time.max() - b.entry_time.min()).total_seconds()/60) if len(b) else np.nan,
        "parent_span_minutes": float((p.exit_time.max() - p.entry_time.min()).total_seconds()/60) if len(p) else np.nan,
        "base_median_duration_seconds": float((b.exit_time-b.entry_time).dt.total_seconds().median()) if len(b) else np.nan,
        "parent_median_duration_seconds": float((p.exit_time-p.entry_time).dt.total_seconds().median()) if len(p) else np.nan,
    })
per_file = pd.DataFrame(rows)

classification_counts = classes.classification.value_counts().to_dict()
classification_pct = (classes.classification.value_counts(normalize=True)*100).round(2).to_dict()
reverse_counts = reverse_classes.classification.value_counts().to_dict()
reverse_pct = (reverse_classes.classification.value_counts(normalize=True)*100).round(2).to_dict()

result = {
    "coverage": {
        "base_keys": len(base_keys),
        "parent_keys": len(parent_keys),
        "shared_keys": len(shared),
        "base_only": sorted(base_keys-parent_keys),
        "parent_only": sorted(parent_keys-base_keys),
    },
    "counts": {
        "base_all_positions": int(len(base)),
        "base_all_projected": int(base.parent1_match.sum()),
        "base_shared_positions": int(len(base_shared)),
        "base_shared_projected": int(base_shared.parent1_match.sum()),
        "parent_all_positions": int(len(parent)),
        "parent_shared_positions": int(len(parent_shared)),
        "shared_ratio": float(len(parent_shared)/base_shared.parent1_match.sum()),
    },
    "durations": {
        "base_all": duration_summary(base),
        "base_projected": duration_summary(base[base.parent1_match]),
        "parent_all": duration_summary(parent),
        "parent_shared": duration_summary(parent_shared),
    },
    "parent_entry_classification": {
        "counts": {str(k): int(v) for k,v in classification_counts.items()},
        "pct": {str(k): float(v) for k,v in classification_pct.items()},
    },
    "base_projected_entry_classification": {
        "counts": {str(k): int(v) for k,v in reverse_counts.items()},
        "pct": {str(k): float(v) for k,v in reverse_pct.items()},
    },
    "parent_reentry_idle": {
        "repeat_n": int(len(repeat_idle)),
        "median_seconds": float(repeat_idle.median()),
        "p25_seconds": float(repeat_idle.quantile(.25)),
        "p75_seconds": float(repeat_idle.quantile(.75)),
        "within_1s": int(repeat_idle.le(1).sum()),
        "within_5s": int(repeat_idle.le(5).sum()),
        "within_20s": int(repeat_idle.le(20).sum()),
        "within_70s": int(repeat_idle.le(70).sum()),
    },
    "exact_metric_differences": {
        "n": int(len(metric_diff_df)),
        "ema_abs_median": float((metric_diff_df.parent_ema-metric_diff_df.base_ema).abs().median()) if len(metric_diff_df) else None,
        "ema_abs_p90": float((metric_diff_df.parent_ema-metric_diff_df.base_ema).abs().quantile(.9)) if len(metric_diff_df) else None,
        "recent_abs_median": float((metric_diff_df.parent_recent-metric_diff_df.base_recent).abs().median()) if len(metric_diff_df) else None,
        "recent_abs_p90": float((metric_diff_df.parent_recent-metric_diff_df.base_recent).abs().quantile(.9)) if len(metric_diff_df) else None,
        "atr_slope_abs_median": float((metric_diff_df.parent_atr_slope-metric_diff_df.base_atr_slope).abs().median()) if len(metric_diff_df) else None,
    },
}

per_file.to_csv(OUT/"per_file.csv", index=False)
classes.to_csv(OUT/"parent_entry_classification.csv", index=False)
reverse_classes.to_csv(OUT/"base_projected_entry_classification.csv", index=False)
metric_diff_df.to_csv(OUT/"exact_metric_differences.csv", index=False)
cadence.to_csv(OUT/"parent_reentry_cadence.csv", index=False)
(OUT/"summary.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
print(json.dumps(result, indent=2))
print("\nLARGEST RATIOS")
print(per_file[per_file.in_base & per_file.in_parent].sort_values("ratio_parent_to_projection", ascending=False).head(15).to_string(index=False))
print("\nLARGEST SESSION SPAN DIFFERENCES")
per_file["span_diff"] = per_file.parent_span_minutes - per_file.base_span_minutes
print(per_file[per_file.in_base & per_file.in_parent].sort_values("span_diff", key=lambda s:s.abs(), ascending=False).head(15).to_string(index=False))
