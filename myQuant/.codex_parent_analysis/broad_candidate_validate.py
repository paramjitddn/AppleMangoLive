from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used",
    "entry_decision_id", "entry_atr_slope_num", "entry_ema_gap_signed_num",
    "seconds_since_last_entry", "atr", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_gap_slope_points", "adverse_recent_velocity",
    "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5",
]
ENTRY_COLS = ["entry_decision_id", "ema_gap_delta_last5"]

df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
entry = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLS)
df = df.merge(entry, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")

CANDIDATES = {
    "ARV [-24,-22)": ("adverse_recent_velocity", -24.0, -22.0),
    "ARV broad [-24.5,-21.5)": ("adverse_recent_velocity", -24.5, -21.5),
    "Session velocity [-20,-18)": ("adverse_session_velocity", -20.0, -18.0),
    "EMA fast [.23,.28)": ("ema_fast_slope_points", 0.23, 0.28),
    "EMA fast [.23,.285)": ("ema_fast_slope_points", 0.23, 0.285),
    "EMA fast high [.53,1.00)": ("ema_fast_slope_points", 0.53, 1.00),
    "Entry ATR slope [-.0175,-.015)": ("entry_atr_slope_num", -0.0175, -0.015),
    "Entry ATR slope broad [-.018,-.014)": ("entry_atr_slope_num", -0.018, -0.014),
    "ATR d5 expansion [.022,.034)": ("atr_delta_last5", 0.022, 0.034),
    "ATR d5 expansion broad [.020,.035)": ("atr_delta_last5", 0.020, 0.035),
    "Spacing [111,115)": ("seconds_since_last_entry", 111.0, 115.0),
    "Spacing broad [110,116)": ("seconds_since_last_entry", 110.0, 116.0),
    "Gap slope [.018,.024)": ("ema_gap_slope_points", 0.018, 0.024),
    "Gap slope broad [.017,.025)": ("ema_gap_slope_points", 0.017, 0.025),
    "Entry EMA gap [.18,.21)": ("entry_ema_gap_signed_num", 0.18, 0.21),
    "Entry EMA gap broad [.175,.215)": ("entry_ema_gap_signed_num", 0.175, 0.215),
    "Session high [63,70.5)": ("adverse_points_session_high", 63.0, 70.5),
    "Session high broad [62,71)": ("adverse_points_session_high", 62.0, 71.0),
    "EMA gap d5 [.225,.250)": ("ema_gap_delta_last5", 0.225, 0.250),
    "Adverse/min [-21,-18.5)": ("adverse_per_minute_last10", -21.0, -18.5),
    "Adverse/trade [1.48,1.65)": ("adverse_per_trade_last5", 1.48, 1.65),
    "ATR pct [7,10.5)": ("atr_pct_change_last3", 7.0, 10.5),
}


def pf(y):
    gains = y[y > 0].sum()
    losses = -y[y < 0].sum()
    return float(gains / losses) if losses else float("inf")


def summarize(mask):
    d = df.loc[mask].copy()
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    y = d.points.dropna().to_numpy(float)
    large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | d.points.le(-5.0)
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "n": int(len(d)), "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)), "avg": float(np.nanmean(y)), "pf": pf(y),
        "median": float(np.nanmedian(y)), "skew": float(pd.Series(y).skew()),
        "bsl_pct": float(terminal.eq("BSL").mean() * 100),
        "large_pct": float(large.mean() * 100),
        "loss5_pct": float(d.points.le(-5.0).mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "month": {str(int(k)): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in month.iterrows()},
        "side": {str(k): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in side.iterrows()},
    }


def cluster_bootstrap(mask, iterations=2500, seed=9187):
    d = df.loc[mask & df.points.notna(), ["source_file", "points"]]
    groups = [g.points.to_numpy(float) for _, g in d.groupby("source_file")]
    rng = np.random.default_rng(seed)
    means = np.empty(iterations)
    for i in range(iterations):
        chosen = rng.integers(0, len(groups), len(groups))
        values = np.concatenate([groups[j] for j in chosen])
        means[i] = values.mean()
    return {
        "low95": float(np.quantile(means, 0.025)),
        "high95": float(np.quantile(means, 0.975)),
        "p_positive": float((means > 0).mean()),
    }


results = {}
for i, (name, (metric, low, high)) in enumerate(CANDIDATES.items()):
    x = pd.to_numeric(df[metric], errors="coerce")
    mask = x.ge(low) & x.lt(high)
    s = summarize(mask)
    s.update({"metric": metric, "low": low, "high": high})
    s["bootstrap"] = cluster_bootstrap(mask, seed=9187 + i)
    width = high - low
    perturb = []
    for dl in (-0.10, 0.0, 0.10):
        for dh in (-0.10, 0.0, 0.10):
            p_low, p_high = low + dl * width, high + dh * width
            ps = summarize(x.ge(p_low) & x.lt(p_high))
            perturb.append({"low": p_low, "high": p_high, "n": ps["n"], "avg": ps["avg"], "pf": ps["pf"], "net": ps["net"]})
    s["boundary"] = {
        "all_positive": all(p["net"] > 0 for p in perturb),
        "min_avg": float(min(p["avg"] for p in perturb)),
        "min_pf": float(min(p["pf"] for p in perturb)),
    }
    results[name] = s

Path(".codex_parent_analysis/broad_candidate_validate.json").write_text(
    json.dumps(results, indent=2, allow_nan=True), encoding="utf-8"
)

rows = []
for name, s in results.items():
    rows.append({
        "name": name, "n": s["n"], "net": round(s["net"], 2),
        "avg": round(s["avg"], 3), "pf": round(s["pf"], 3),
        "skew": round(s["skew"], 3), "bsl": round(s["bsl_pct"], 2),
        "large": round(s["large_pct"], 2), "boot_low": round(s["bootstrap"]["low95"], 3),
        "boundary_min_avg": round(s["boundary"]["min_avg"], 3),
        "sep": round(s["month"].get("9", {}).get("sum", 0), 1),
        "oct": round(s["month"].get("10", {}).get("sum", 0), 1),
        "nov": round(s["month"].get("11", {}).get("sum", 0), 1),
        "call": round(s["side"].get("C", {}).get("sum", 0), 1),
        "put": round(s["side"].get("P", {}).get("sum", 0), 1),
    })
print(pd.DataFrame(rows).sort_values(["avg", "n"], ascending=[False, False]).to_string(index=False))
