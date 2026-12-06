from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "hard_adverse",
    "term_signed_points_used", "entry_decision_id", "entry_atr_slope_num",
    "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "momentum_quality", "adverse_recent_velocity", "adverse_points_recent_high",
    "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5",
]
ENTRY_COLS = [
    "entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5",
    "momentum_delta_last3", "green_ticks",
]


df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
entry = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLS)
df = df.merge(entry, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["entry_time_seconds"] = (
    df.entry_time.dt.hour * 3600
    + df.entry_time.dt.minute * 60
    + df.entry_time.dt.second
)
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")


def profit_factor(values):
    y = np.asarray(values, float)
    y = y[np.isfinite(y)]
    loss = -y[y < 0].sum()
    return float(y[y > 0].sum() / loss) if loss else float("inf")


def bootstrap_file_mean(d, reps=5000, seed=1259):
    by_file = d.groupby("source_file").points.agg(["sum", "count"])
    a = by_file[["sum", "count"]].to_numpy(float)
    if not len(a):
        return [float("nan")] * 3
    rng = np.random.default_rng(seed)
    out = np.empty(reps)
    for i in range(reps):
        draw = a[rng.integers(0, len(a), len(a))]
        out[i] = draw[:, 0].sum() / max(draw[:, 1].sum(), 1)
    return [float(x) for x in np.quantile(out, [0.025, 0.5, 0.975])]


def summary(mask, bootstrap=False):
    d = df.loc[mask].copy()
    if d.empty:
        return None
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    y = d.points.dropna().to_numpy(float)
    native_large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | d.points.le(-5)
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    terminal_counts = terminal.value_counts(dropna=False)
    result = {
        "n": int(len(d)), "points_n": int(len(y)), "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)), "avg": float(np.nanmean(y)),
        "pf": profit_factor(y), "skew": float(pd.Series(y).skew()),
        "win_pct": float((y > 0).mean() * 100), "median": float(np.nanmedian(y)),
        "p10": float(np.nanquantile(y, .10)), "p90": float(np.nanquantile(y, .90)),
        "worst": float(np.nanmin(y)), "best": float(np.nanmax(y)),
        "bsl": float(terminal.eq("BSL").mean() * 100),
        "large": float(native_large.mean() * 100),
        "hard": float(terminal.isin(["BSL", "CTS1-H"]).mean() * 100),
        "loss5": float(d.points.le(-5).mean() * 100),
        "loss75": float(d.points.le(-7.5).mean() * 100),
        "loss10": float(d.points.le(-10).mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "month": {str(int(k)): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in month.iterrows()},
        "side": {str(k): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in side.iterrows()},
        "terminal": {str(k): int(v) for k, v in terminal_counts.items()},
    }
    if bootstrap:
        result["boot_avg_95"] = bootstrap_file_mean(d)
    return result


gap = df.entry_ema_gap_signed_num.ge(.325) & df.entry_ema_gap_signed_num.lt(.475)
atr_neg = df.entry_atr_slope_num.ge(-.03) & df.entry_atr_slope_num.lt(0)
spacing = df.seconds_since_last_entry.ge(20) & df.seconds_since_last_entry.lt(70)
stack = gap & atr_neg & spacing

funnel = {
    "dataset": summary(pd.Series(True, index=df.index)),
    "gap": summary(gap),
    "gap_atr": summary(gap & atr_neg),
    "gap_spacing": summary(gap & spacing),
    "atr_spacing": summary(atr_neg & spacing),
    "exact_stack": summary(stack, bootstrap=True),
}


def band_mask(metric, low, high, base):
    x = pd.to_numeric(df[metric], errors="coerce")
    return base & x.ge(low) & x.lt(high)


siblings = {
    "atr_slope_with_gap_and_spacing": [],
    "spacing_with_gap_and_atr": [],
    "gap_with_atr_and_spacing": [],
}

for low, high in [(-1, -.03), (-.03, 0), (0, .03), (.03, 1)]:
    siblings["atr_slope_with_gap_and_spacing"].append({
        "low": low, "high": high,
        "stats": summary(band_mask("entry_atr_slope_num", low, high, gap & spacing)),
    })

for low, high in [(20, 40), (40, 55), (55, 70), (70, 80), (80, 100), (100, 120), (120, 1000)]:
    siblings["spacing_with_gap_and_atr"].append({
        "low": low, "high": high,
        "stats": summary(band_mask("seconds_since_last_entry", low, high, gap & atr_neg)),
    })

for low, high in [(.25, .30), (.30, .325), (.325, .475), (.475, .50), (.50, .55)]:
    siblings["gap_with_atr_and_spacing"].append({
        "low": low, "high": high,
        "stats": summary(band_mask("entry_ema_gap_signed_num", low, high, atr_neg & spacing)),
    })


boundary = {"gap": [], "atr": [], "spacing": []}
for low in [.300, .315, .325, .335, .350]:
    for high in [.450, .475, .500]:
        if high <= low:
            continue
        mask = band_mask("entry_ema_gap_signed_num", low, high, atr_neg & spacing)
        boundary["gap"].append({"low": low, "high": high, "stats": summary(mask)})

for low in [-.040, -.035, -.030, -.025, -.020]:
    for high in [-.010, 0, .005, .010]:
        if high <= low:
            continue
        mask = band_mask("entry_atr_slope_num", low, high, gap & spacing)
        boundary["atr"].append({"low": low, "high": high, "stats": summary(mask)})

for low in [20, 25, 30, 35, 40]:
    for high in [60, 65, 70, 75, 80]:
        if high <= low:
            continue
        mask = band_mask("seconds_since_last_entry", low, high, gap & atr_neg)
        boundary["spacing"].append({"low": low, "high": high, "stats": summary(mask)})


CHILD_METRICS = [
    "atr", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "ema_gap_delta_last5", "momentum_delta_last3", "momentum_quality",
    "green_ticks", "adverse_recent_velocity", "adverse_points_recent_high",
    "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5", "entry_time_seconds",
]


def quantile_bands(metric, bins=4):
    x = pd.to_numeric(df.loc[stack, metric], errors="coerce").dropna()
    if x.nunique() < 3:
        return []
    if x.nunique() <= 12:
        vals = np.sort(x.unique())
        edges = list(vals)
        edges.append(np.nextafter(vals[-1], np.inf))
        return [(float(a), float(b)) for a, b in zip(edges[:-1], edges[1:])]
    edges = np.unique(np.quantile(x, np.linspace(0, 1, bins + 1)))
    edges[-1] = np.nextafter(edges[-1], np.inf)
    return [(float(a), float(b)) for a, b in zip(edges[:-1], edges[1:])]


fourth_layer = []
for metric in CHILD_METRICS:
    x = pd.to_numeric(df[metric], errors="coerce")
    bands = []
    for low, high in quantile_bands(metric):
        s = summary(stack & x.ge(low) & x.lt(high))
        if s is None:
            continue
        bands.append({"low": low, "high": high, "stats": s})
    if not bands:
        continue
    avgs = np.array([b["stats"]["avg"] for b in bands])
    score = float(np.nanmax(avgs) - np.nanmin(avgs))
    fourth_layer.append({"metric": metric, "separation": score, "bands": bands})

fourth_layer.sort(key=lambda r: r["separation"], reverse=True)


spacing80 = df.seconds_since_last_entry.ge(20) & df.seconds_since_last_entry.lt(80)
broad_stack = gap & atr_neg & spacing80


def quantile_bands_for(base, metric, bins=5):
    x = pd.to_numeric(df.loc[base, metric], errors="coerce").dropna()
    if x.nunique() < 3:
        return []
    if x.nunique() <= 12:
        vals = np.sort(x.unique())
        edges = list(vals)
        edges.append(np.nextafter(vals[-1], np.inf))
        return [(float(a), float(b)) for a, b in zip(edges[:-1], edges[1:])]
    edges = np.unique(np.quantile(x, np.linspace(0, 1, bins + 1)))
    edges[-1] = np.nextafter(edges[-1], np.inf)
    return [(float(a), float(b)) for a, b in zip(edges[:-1], edges[1:])]


fourth_layer_spacing80 = []
for metric in CHILD_METRICS:
    x = pd.to_numeric(df[metric], errors="coerce")
    bands = []
    for low, high in quantile_bands_for(broad_stack, metric, bins=5):
        s = summary(broad_stack & x.ge(low) & x.lt(high))
        if s is None:
            continue
        bands.append({"low": low, "high": high, "stats": s})
    if not bands:
        continue
    avgs = np.array([b["stats"]["avg"] for b in bands])
    fourth_layer_spacing80.append({
        "metric": metric,
        "separation": float(np.nanmax(avgs) - np.nanmin(avgs)),
        "bands": bands,
    })
fourth_layer_spacing80.sort(key=lambda r: r["separation"], reverse=True)


FOURTH_CANDIDATES = [
    ("near-neutral recent velocity", "adverse_recent_velocity", -.5, 8.0,
     [(-1, 8), (-.5, 6), (-.5, 10), (-.25, 8), (0, 8)]),
    ("moderate recent adverse per trade", "adverse_per_trade_last5", .30, .80,
     [(.25, .80), (.30, .75), (.30, .85), (.35, .80), (.25, .85)]),
    ("session adverse high pocket", "adverse_points_session_high", 28, 44,
     [(25, 44), (28, 42), (28, 46), (30, 44), (25, 46)]),
    ("negative momentum delta", "momentum_delta_last3", -10, 0,
     [(-15, 0), (-10, 5), (-15, 5), (-20, 0), (-10, 10)]),
    ("late clock", "entry_time_seconds", 50400, 54600,
     [(50100, 54600), (50400, 54300), (50700, 54600), (50100, 54300), (50400, 54000)]),
]
fourth_candidate_variants = []
for name, metric, low, high, variants in FOURTH_CANDIDATES:
    x = pd.to_numeric(df[metric], errors="coerce")
    main = broad_stack & x.ge(low) & x.lt(high)
    nearby = []
    for vlow, vhigh in variants:
        s = summary(broad_stack & x.ge(vlow) & x.lt(vhigh))
        nearby.append({"low": vlow, "high": vhigh, "stats": s})
    fourth_candidate_variants.append({
        "name": name, "metric": metric, "low": low, "high": high,
        "stats": summary(main, bootstrap=True), "nearby": nearby,
    })


STACK_VARIANTS = [
    ("exact", .325, .475, -.030, 0, 20, 70),
    ("gap expanded", .300, .475, -.030, 0, 20, 70),
    ("ATR expanded", .325, .475, -.035, 0, 20, 70),
    ("spacing expanded", .325, .475, -.030, 0, 20, 75),
    ("all modestly expanded", .300, .475, -.035, 0, 20, 75),
    ("rounded robust core", .315, .475, -.035, 0, 20, 75),
    ("higher-quality core", .315, .450, -.025, 0, 35, 75),
    ("near-neutral spacing pocket", .325, .475, -.030, 0, 55, 70),
]
stack_variants = []
for name, glow, ghigh, alow, ahigh, slow, shigh in STACK_VARIANTS:
    mask = (
        df.entry_ema_gap_signed_num.ge(glow) & df.entry_ema_gap_signed_num.lt(ghigh)
        & df.entry_atr_slope_num.ge(alow) & df.entry_atr_slope_num.lt(ahigh)
        & df.seconds_since_last_entry.ge(slow) & df.seconds_since_last_entry.lt(shigh)
    )
    stack_variants.append({
        "name": name, "gap": [glow, ghigh], "atr": [alow, ahigh],
        "spacing": [slow, shigh], "stats": summary(mask, bootstrap=True),
    })


output = {
    "definitions": {
        "gap": [.325, .475], "atr_slope": [-.03, 0], "spacing": [20, 70],
    },
    "funnel": funnel,
    "siblings": siblings,
    "boundary": boundary,
    "fourth_layer": fourth_layer,
    "broad_stack_spacing80": summary(broad_stack, bootstrap=True),
    "fourth_layer_spacing80": fourth_layer_spacing80,
    "fourth_candidate_variants": fourth_candidate_variants,
    "stack_variants": stack_variants,
}

Path(".codex_parent_analysis/stack_gap_atr_spacing_research.json").write_text(
    json.dumps(output, indent=2, allow_nan=True), encoding="utf-8"
)


def compact(s):
    if s is None:
        return None
    return {
        "n": s["n"], "points_n": s["points_n"], "net": round(s["net"], 2),
        "avg": round(s["avg"], 3), "pf": round(s["pf"], 3),
        "skew": round(s["skew"], 3), "bsl": round(s["bsl"], 2),
        "large": round(s["large"], 2), "loss5": round(s["loss5"], 2),
        "loo": round(s["worst_loo"], 2),
        "months": {k: round(v["sum"], 1) for k, v in s["month"].items()},
        "sides": {k: round(v["sum"], 1) for k, v in s["side"].items()},
    }


print("FUNNEL")
for name, stats in funnel.items():
    print(name, json.dumps(compact(stats)))
print("EXACT_DETAIL", json.dumps(funnel["exact_stack"]))
print("SIBLINGS")
for family, rows in siblings.items():
    for row in rows:
        print(family, row["low"], row["high"], json.dumps(compact(row["stats"])))
print("TOP_BOUNDARIES")
for family, rows in boundary.items():
    ranked = sorted(
        [r for r in rows if r["stats"] and r["stats"]["n"] >= 25],
        key=lambda r: (r["stats"]["worst_loo"] > 0, r["stats"]["avg"], r["stats"]["n"]),
        reverse=True,
    )
    for row in ranked[:8]:
        print(family, row["low"], row["high"], json.dumps(compact(row["stats"])))
print("FOURTH_LAYER")
for axis in fourth_layer[:12]:
    print(axis["metric"], round(axis["separation"], 3), json.dumps([
        {"low": round(b["low"], 6), "high": round(b["high"], 6), **compact(b["stats"])}
        for b in axis["bands"]
    ]))
print("STACK_VARIANTS")
for row in stack_variants:
    print(row["name"], row["gap"], row["atr"], row["spacing"], json.dumps(compact(row["stats"])), row["stats"].get("boot_avg_95"))
