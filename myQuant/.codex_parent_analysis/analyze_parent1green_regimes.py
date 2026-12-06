from __future__ import annotations

import json
import os
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(os.environ.get(
    "PARENT_ANALYSIS_OUT_DIR",
    str(Path(__file__).resolve().parent / "parent1green_analysis"),
))
P = pd.read_csv(ROOT / "positions.csv")
P["entry_time"] = pd.to_datetime(P.entry_time, errors="coerce")
P["exit_time"] = pd.to_datetime(P.exit_time, errors="coerce")
P["month"] = P.entry_time.dt.strftime("%Y-%m")
P["charge_points"] = P.gross_points - P.net_points
P["duration_seconds"] = (P.exit_time - P.entry_time).dt.total_seconds()
MONTHS = sorted(P.month.dropna().unique())


def stats(df: pd.DataFrame) -> dict:
    win = float(df.loc[df.gross_points > 0, "gross_points"].sum())
    loss = float(df.loc[df.gross_points < 0, "gross_points"].sum())
    month_points = df.groupby("month").gross_points.sum().reindex(MONTHS, fill_value=0.0)
    month_n = df.groupby("month").size().reindex(MONTHS, fill_value=0)
    month_pf = {}
    for month in MONTHS:
        d = df[df.month.eq(month)]
        w = d.loc[d.gross_points > 0, "gross_points"].sum()
        l = d.loc[d.gross_points < 0, "gross_points"].sum()
        month_pf[month] = float(w / abs(l)) if l < 0 else None
    return {
        "n": int(len(df)),
        "gross_points": float(df.gross_points.sum()),
        "winner_points": win,
        "loss_points": loss,
        "point_pf": float(win / abs(loss)) if loss < 0 else None,
        "charge_points": float(df.charge_points.sum()),
        "net_points": float(df.net_points.sum()),
        "mean_points": float(df.gross_points.mean()) if len(df) else None,
        "win_rate": float((df.gross_points > 0).mean()) if len(df) else None,
        "large_loss_n": int(df.large_loss.astype(bool).sum()),
        "large_loss_pct": float(df.large_loss.astype(bool).mean()) if len(df) else None,
        "standalone_bsl_n": int(df.standalone_bsl.astype(bool).sum()),
        "standalone_bsl_pct": float(df.standalone_bsl.astype(bool).mean()) if len(df) else None,
        "positive_months": int((month_points > 0).sum()),
        "min_month_points": float(month_points.min()),
        "month_points": {k: float(v) for k, v in month_points.items()},
        "month_n": {k: int(v) for k, v in month_n.items()},
        "month_pf": month_pf,
    }


metric_specs = {
    "entry_ema_gap_signed": ("d_entry_ema_gap_signed", [.15, .20, .225, .25, .275, .30, .325, .35, .375, .40, .45, .525]),
    "recent_high": ("d_adverse_points_recent_high", [3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]),
    "green_ticks": ("d_green_ticks", [6, 7, 8, 9, 10, 12, 14, 17]),
    "entry_atr_slope": ("d_entry_atr_slope", [-np.inf, -.05, -.03, -.02, -.01, 0, .01, .02, .03, .05, .08, np.inf]),
    "entry_atr": ("d_entry_atr", [-np.inf, .10, .15, .20, .25, .30, .40, .50, .70, 1.0, np.inf]),
    "adverse_velocity": ("d_adverse_recent_velocity", [-np.inf, -100, -80, -60, -40, -30, -20, -15, -10, -5, 0, 10, 20, np.inf]),
    "adverse_energy": ("d_adverse_per_minute_last10", [-np.inf, -100, -80, -60, -40, -30, -20, -15, -10, -5, 0, 10, 20, np.inf]),
    "session_high": ("d_adverse_points_session_high", [3, 5, 10, 15, 20, 30, 40, 50, 75, 100, 150, np.inf]),
    "momentum": ("d_momentum_delta_last3", [-np.inf, -20, -10, 0, 10, 20, 30, 40, np.inf]),
    "ema_gap_slope": ("d_ema_gap_slope_points", [-np.inf, 0, .01, .02, .03, .05, .075, .10, .15, .20, np.inf]),
    "spacing": ("d_seconds_since_last_entry", [-np.inf, 20, 70, 120, 180, 300, 600, np.inf]),
    "entry_time": ("d_entry_time_seconds", [9.25*3600, 10*3600, 10.5*3600, 11*3600, 11.5*3600, 12*3600, 12.5*3600, 13*3600, 13.5*3600, 14*3600, 14.5*3600, 15.25*3600]),
    "momentum_quality": ("a_momentum_quality", [10, 30, 40, 50, 60, 70, 80, 90, 101]),
}


conditions: list[dict] = []
for metric, (col, raw_bounds) in metric_specs.items():
    bounds = sorted(set(float(v) for v in raw_bounds))
    series = pd.to_numeric(P[col], errors="coerce")
    for i, low in enumerate(bounds[:-1]):
        for high in bounds[i + 1:]:
            mask = series.ge(low) & series.lt(high)
            n = int(mask.sum())
            if n < 120 or n >= len(P):
                continue
            label = f"{metric} [{low:g},{high:g})"
            conditions.append({"metric": metric, "column": col, "low": low, "high": high, "label": label, "mask": mask})


single_rows = []
for cond in conditions:
    s = stats(P[cond["mask"]])
    single_rows.append({k: v for k, v in cond.items() if k != "mask"} | s)
single = pd.DataFrame(single_rows)

# Keep a bounded, broad set for transparent two-condition intersections.
eligible = single[
    (single.n >= 250)
    & single.month_n.map(lambda d: min(d.values()) >= 35)
].copy()
eligible["rank_score"] = (
    eligible.positive_months * 100
    + eligible.point_pf.fillna(0) * 10
    - eligible.large_loss_pct * 100
    + eligible.gross_points / 100
)
eligible = eligible.sort_values("rank_score", ascending=False).groupby("metric").head(4)
cond_by_label = {c["label"]: c for c in conditions}

pair_rows = []
for left, right in combinations(eligible.to_dict("records"), 2):
    if left["metric"] == right["metric"]:
        continue
    lm = cond_by_label[left["label"]]["mask"]
    rm = cond_by_label[right["label"]]["mask"]
    frame = P[lm & rm]
    if len(frame) < 150:
        continue
    s = stats(frame)
    if min(s["month_n"].values()) < 25:
        continue
    pair_rows.append({
        "condition_1": left["label"],
        "condition_2": right["label"],
        "metric_1": left["metric"],
        "metric_2": right["metric"],
        **s,
    })
pair = pd.DataFrame(pair_rows).drop_duplicates(["condition_1", "condition_2"])

# Targeted avoids: remove no more than 35%, remove a disproportionate share of
# large losses, and demand non-positive removed points in at least two months.
base = stats(P)
avoid_rows = []
for cond in conditions:
    removed = P[cond["mask"]]
    kept = P[~cond["mask"]]
    if len(removed) < 40 or len(removed) > .35 * len(P) or len(kept) < 800:
        continue
    rs = stats(removed)
    ks = stats(kept)
    neg_months = sum(v < 0 for v in rs["month_points"].values())
    avoid_rows.append({
        "avoid_slice": cond["label"],
        "metric": cond["metric"],
        "removed_n": rs["n"],
        "removed_points": rs["gross_points"],
        "removed_large_loss_n": rs["large_loss_n"],
        "removed_large_loss_share": rs["large_loss_n"] / base["large_loss_n"],
        "removed_winner_points": rs["winner_points"],
        "removed_loss_points": rs["loss_points"],
        "removed_negative_months": neg_months,
        "removed_month_points": rs["month_points"],
        "kept_n": ks["n"],
        "kept_points": ks["gross_points"],
        "kept_pf": ks["point_pf"],
        "kept_net_points": ks["net_points"],
        "kept_large_loss_n": ks["large_loss_n"],
        "kept_large_loss_pct": ks["large_loss_pct"],
        "kept_bsl_pct": ks["standalone_bsl_pct"],
        "kept_positive_months": ks["positive_months"],
        "kept_month_points": ks["month_points"],
    })
avoids = pd.DataFrame(avoid_rows)
if not avoids.empty:
    avoids["ll_efficiency"] = avoids.removed_large_loss_share / (avoids.removed_n / len(P))

# Metric-by-month fixed bins for the main comparison table.
bin_rows = []
for metric, (col, raw_bounds) in metric_specs.items():
    bounds = sorted(set(float(v) for v in raw_bounds))
    bucket = pd.cut(pd.to_numeric(P[col], errors="coerce"), bounds, right=False, include_lowest=True)
    for interval, group in P.groupby(bucket, observed=True):
        s = stats(group)
        bin_rows.append({"metric": metric, "slice": str(interval), **s})
bins = pd.DataFrame(bin_rows)

# Compact result sets.
stable_single = single[
    (single.n >= 300)
    & (single.positive_months == len(MONTHS))
    & single.month_n.map(lambda d: min(d.values()) >= 50)
].sort_values(["large_loss_pct", "point_pf", "gross_points"], ascending=[True, False, False])

stable_pair = pair[
    (pair.positive_months == len(MONTHS))
].sort_values(["large_loss_n", "large_loss_pct", "point_pf", "gross_points"], ascending=[True, True, False, False])

strict_pair = pair[
    (pair.positive_months == len(MONTHS))
    & (pair.large_loss_pct <= .03)
].sort_values(["large_loss_n", "point_pf", "gross_points"], ascending=[True, False, False])

stable_avoids = avoids[
    (avoids.removed_negative_months >= 2)
    & (avoids.kept_positive_months == len(MONTHS))
].sort_values(["kept_large_loss_n", "ll_efficiency", "kept_pf"], ascending=[True, False, False])

for name, frame in {
    "metric_month_bins.csv": bins,
    "single_candidates.csv": single.drop(columns=[c for c in []]),
    "pair_candidates.csv": pair,
    "avoid_candidates_points.csv": avoids,
    "stable_single.csv": stable_single,
    "stable_pair.csv": stable_pair,
    "strict_pair.csv": strict_pair,
    "stable_avoids.csv": stable_avoids,
}.items():
    frame.to_csv(ROOT / name, index=False)

result = {
    "overall": base,
    "months": {m: stats(P[P.month.eq(m)]) for m in MONTHS},
    "large_loss_exit_paths": P[P.large_loss.astype(bool)].exit_path.value_counts().to_dict(),
    "large_loss_points": float(P.loc[P.large_loss.astype(bool), "gross_points"].sum()),
    "standalone_bsl_points": float(P.loc[P.standalone_bsl.astype(bool), "gross_points"].sum()),
    "post_tp1": stats(P[P.has_tp1.astype(bool)]),
    "pre_tp1": stats(P[~P.has_tp1.astype(bool)]),
    "stable_single_top": stable_single.head(20).to_dict("records"),
    "stable_pair_top": stable_pair.head(30).to_dict("records"),
    "strict_pair_top": strict_pair.head(20).to_dict("records"),
    "stable_avoid_top": stable_avoids.head(20).to_dict("records"),
}
(ROOT / "regime_summary.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
print(json.dumps(result, indent=2, default=str))
