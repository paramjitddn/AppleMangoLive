from pathlib import Path
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")
pos_cols = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used", "entry_decision_id",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3", "ema_fast_slope_points",
    "ema_slow_slope_points", "ema_gap_slope_points", "momentum_quality", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5",
]
extra_cols = ["entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5", "momentum_delta_last3", "momentum_slope_last3", "green_ticks"]
d = pd.read_excel(RAW, sheet_name="AllPositions", usecols=pos_cols)
e = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=extra_cols)
d = d.merge(e, on="entry_decision_id", how="left", validate="one_to_one")
d["entry_time"] = pd.to_datetime(d.entry_time, errors="coerce")
d["entry_time_seconds"] = d.entry_time.dt.hour * 3600 + d.entry_time.dt.minute * 60 + d.entry_time.dt.second
d["month"] = d.entry_time.dt.month
d["points"] = pd.to_numeric(d.term_signed_points_used, errors="coerce")

PARENTS = {
    "ADV_VEL": ("adverse_recent_velocity", -24, -22),
    "ATR_D5": ("atr_delta_last5", -.007, -.004),
    "EMA_GAP_D5": ("ema_gap_delta_last5", .45, .47),
    "EMA_FAST": ("ema_fast_slope_points", .23, .28),
    "MOM_QUALITY": ("momentum_quality", 90, 101),
    "EMA_SLOW": ("ema_slow_slope_points", .06, .07),
    "EMA_GAP_SLOPE": ("ema_gap_slope_points", .12, .14),
}

AXES = {
    "ADV_VEL": {
        "momentum_delta_last3": [-np.inf, -20, -10, 0, 10, 20, 30, np.inf],
        "atr": [-np.inf, .25, .35, .45, np.inf],
    },
    "ATR_D5": {
        "entry_atr_slope_num": [-np.inf, -.01, -.001, .005, np.inf],
        "momentum_delta_last3": [-np.inf, -30, -10, 10, 30, np.inf],
        "ema_gap_slope_points": [-np.inf, .005, .025, .05, np.inf],
    },
    "EMA_GAP_D5": {
        "green_ticks": [-np.inf, 3, 4, 5, 6, 7, 8, np.inf],
        "ema_gap_slope_points": [-np.inf, -.25, 0, .10, .20, np.inf],
        "atr": [-np.inf, .25, .35, .475, np.inf],
    },
    "EMA_FAST": {
        "adverse_recent_velocity": [-np.inf, -32, -15, -5, 5, np.inf],
        "entry_ema_gap_signed_num": [-np.inf, 0, .25, .5, .9, np.inf],
        "atr_pct_change_last3": [-np.inf, -10, 0, 5, 20, np.inf],
    },
    "MOM_QUALITY": {
        "ema_slow_slope_points": [-np.inf, .2, .8, 1.7, np.inf],
        "adverse_recent_velocity": [-np.inf, -6, -1.5, 3, np.inf],
        "green_ticks": [-np.inf, 6, 10, 20, np.inf],
    },
    "EMA_SLOW": {
        "adverse_per_trade_last5": [-np.inf, .5, 1, 1.5, 2.5, np.inf],
        "adverse_points_session_high": [-np.inf, 20, 50, 100, np.inf],
    },
    "EMA_GAP_SLOPE": {
        "entry_ema_gap_signed_num": [-np.inf, 0, .2, .38, .53, np.inf],
        "adverse_points_recent_high": [-np.inf, 2, 4.25, 7, 15, np.inf],
    },
}


def stat(mask):
    z = d.loc[mask & d.points.notna()].copy()
    y = z.points.to_numpy(float)
    if not len(y):
        return None
    gain, loss = y[y > 0].sum(), -y[y < 0].sum()
    sd = y.std(ddof=1) if len(y) > 1 else np.nan
    skew = np.nan if len(y) < 3 or not np.isfinite(sd) or sd == 0 else len(y) / ((len(y)-1)*(len(y)-2)) * np.sum(((y-y.mean())/sd)**3)
    files = z.groupby("source_file").points.sum()
    months = z.groupby("month").points.agg(["size", "sum", "mean"])
    sides = z[z.side.isin(["C", "P"])].groupby("side").points.agg(["size", "sum", "mean"])
    return {
        "n": len(z), "files": z.source_file.nunique(), "net": y.sum(), "avg": y.mean(),
        "pf": gain/loss if loss else np.inf, "win": (y>0).mean()*100, "skew": skew,
        "p10": np.quantile(y,.1), "p90": np.quantile(y,.9), "worst_loo": y.sum()-files.max(),
        "month_pos": int((months["sum"]>0).sum()), "month_min": months["mean"].min(),
        "c_avg": sides.loc["C","mean"] if "C" in sides.index else np.nan,
        "p_avg": sides.loc["P","mean"] if "P" in sides.index else np.nan,
    }


for pname, (pmetric, plow, phigh) in PARENTS.items():
    px = pd.to_numeric(d[pmetric], errors="coerce")
    pmask = px.ge(plow) & px.lt(phigh)
    print(f"\n===== {pname} parent={pmetric}[{plow},{phigh}) =====")
    print(pd.DataFrame([stat(pmask)]).to_string(index=False))
    for axis, edges in AXES[pname].items():
        ax = pd.to_numeric(d[axis], errors="coerce")
        rows = []
        for low, high in zip(edges[:-1], edges[1:]):
            m = pmask & ax.ge(low) & ax.lt(high)
            s = stat(m)
            if s is None:
                continue
            rows.append({"axis": axis, "low": low, "high": high, **s})
        print(f"\n-- {axis} sibling bins --")
        print(pd.DataFrame(rows).to_string(index=False))


def cluster_bootstrap(mask, iterations=4000, seed=20260819):
    z = d.loc[mask & d.points.notna(), ["source_file", "points"]]
    groups = [g.points.to_numpy(float) for _, g in z.groupby("source_file")]
    rng = np.random.default_rng(seed)
    means = np.empty(iterations)
    for i in range(iterations):
        pick = rng.integers(0, len(groups), len(groups))
        values = np.concatenate([groups[j] for j in pick])
        means[i] = values.mean()
    return np.quantile(means, .025), np.quantile(means, .975), (means > 0).mean()


BEST = {
    "ADV_MOM20": (("adverse_recent_velocity", -24, -22), ("momentum_delta_last3", 20, 30)),
    "ATR_D5_ENTRY_SLOPE": (("atr_delta_last5", -.007, -.004), ("entry_atr_slope_num", -.01, -.001)),
    "ATR_D5_MOM_NEG": (("atr_delta_last5", -.007, -.004), ("momentum_delta_last3", -30, -10)),
    "EMA_GAP_D5_GREEN6": (("ema_gap_delta_last5", .45, .47), ("green_ticks", 6, 7)),
    "EMA_GAP_D5_LOW_ATR": (("ema_gap_delta_last5", .45, .47), ("atr", -np.inf, .25)),
    "EMA_FAST_ADV_MID": (("ema_fast_slope_points", .23, .28), ("adverse_recent_velocity", -32, -15)),
    "EMA_FAST_HIGH_GAP": (("ema_fast_slope_points", .23, .28), ("entry_ema_gap_signed_num", .9, np.inf)),
    "MOM_Q_HIGH_SLOW": (("momentum_quality", 90, 101), ("ema_slow_slope_points", 1.7, np.inf)),
    "EMA_SLOW_LOW_ADV_TRADE": (("ema_slow_slope_points", .06, .07), ("adverse_per_trade_last5", -np.inf, .5)),
    "EMA_GAP_SLOPE_MID_GAP": (("ema_gap_slope_points", .12, .14), ("entry_ema_gap_signed_num", .38, .53)),
}
print("\n===== CLUSTER BOOTSTRAP OF SELECTED CHILD BINS =====")
boot_rows = []
best_masks = {}
for i, (name, (p, c)) in enumerate(BEST.items()):
    pm, pl, ph = p
    cm, cl, ch = c
    px, cx = pd.to_numeric(d[pm], errors="coerce"), pd.to_numeric(d[cm], errors="coerce")
    mask = px.ge(pl) & px.lt(ph) & cx.ge(cl) & cx.lt(ch)
    best_masks[name] = mask
    s = stat(mask)
    low95, high95, ppos = cluster_bootstrap(mask, seed=20260819 + i)
    boot_rows.append({"name": name, **s, "boot_low95": low95, "boot_high95": high95, "boot_p_pos": ppos})
print(pd.DataFrame(boot_rows).to_string(index=False))

print("\n===== SELECTED CHILD CROSS-OVERLAP COUNTS =====")
overlap = pd.DataFrame(index=best_masks, columns=best_masks, dtype=int)
for left, lm in best_masks.items():
    for right, rm in best_masks.items():
        overlap.loc[left, right] = int((lm & rm).sum())
print(overlap.astype(int).to_string())
