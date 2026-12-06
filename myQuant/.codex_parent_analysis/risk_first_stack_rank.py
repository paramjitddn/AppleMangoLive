from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

cols = [
    "entry_ema_gap_signed_num", "entry_atr_slope_num", "seconds_since_last_entry",
    "adverse_points_session_high", "term_signed_points_used", "terminal_class",
    "source_file", "entry_time", "side",
]
df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=cols)
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["month"] = df.entry_time.dt.month


def wilson_upper(events, n, z=1.959963984540054):
    if n <= 0:
        return float("nan")
    p = events / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return float(center + half)


def pf(y):
    y = np.asarray(y, float)
    loss = -y[y < 0].sum()
    return float(y[y > 0].sum() / loss) if loss else float("inf")


def summarize(mask):
    d = df.loc[mask].copy()
    y = d.points.dropna().to_numpy(float)
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    bsl_count = int(terminal.eq("BSL").sum())
    lt5_count = int(d.points.lt(-5).sum())
    le5_count = int(d.points.le(-5).sum())
    lt75_count = int(d.points.lt(-7.5).sum())
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    months = d.groupby("month").points.sum(min_count=1)
    sides = d.groupby(d.side.fillna("MISSING")).points.sum(min_count=1)
    return {
        "n": int(len(d)), "points_n": int(len(y)), "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)), "avg": float(np.nanmean(y)), "pf": pf(y),
        "skew": float(pd.Series(y).skew()), "worst": float(np.nanmin(y)),
        "bsl_count": bsl_count, "bsl_pct": float(100 * bsl_count / len(d)),
        "bsl_upper95": float(100 * wilson_upper(bsl_count, len(d))),
        "lt5_count": lt5_count, "lt5_pct": float(100 * lt5_count / len(d)),
        "lt5_upper95": float(100 * wilson_upper(lt5_count, len(d))),
        "le5_count": le5_count, "lt75_count": lt75_count,
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "month": {str(int(k)): float(v) for k, v in months.items()},
        "side": {str(k): float(v) for k, v in sides.items()},
    }


def mask(glow, ghigh, alow, ahigh, slow, shigh, session=None):
    out = (
        df.entry_ema_gap_signed_num.ge(glow) & df.entry_ema_gap_signed_num.lt(ghigh)
        & df.entry_atr_slope_num.ge(alow) & df.entry_atr_slope_num.lt(ahigh)
        & df.seconds_since_last_entry.ge(slow) & df.seconds_since_last_entry.lt(shigh)
    )
    if session is not None:
        out &= df.adverse_points_session_high.ge(session[0]) & df.adverse_points_session_high.lt(session[1])
    return out


CANDIDATES = [
    ("exact", (.325, .475, -.03, 0, 20, 70), None),
    ("gap expanded", (.300, .475, -.03, 0, 20, 70), None),
    ("spacing 20-75", (.325, .475, -.03, 0, 20, 75), None),
    ("spacing 30-75", (.325, .475, -.03, 0, 30, 75), None),
    ("spacing 40-70", (.325, .475, -.03, 0, 40, 70), None),
    ("spacing 40-75", (.325, .475, -.03, 0, 40, 75), None),
    ("spacing 55-70", (.325, .475, -.03, 0, 55, 70), None),
    ("spacing 20-80", (.325, .475, -.03, 0, 20, 80), None),
    ("all modest expanded", (.300, .475, -.035, 0, 20, 75), None),
    ("positive-skew session child", (.325, .475, -.03, 0, 20, 80), (28, 44)),
]

out = []
for name, bounds, session in CANDIDATES:
    stats = summarize(mask(*bounds, session=session))
    stats["risk_upper95"] = max(stats["bsl_upper95"], stats["lt5_upper95"])
    out.append({"name": name, "bounds": bounds, "session": session, "stats": stats})

out.sort(key=lambda r: (r["stats"]["risk_upper95"], -r["stats"]["n"]))
Path(".codex_parent_analysis/risk_first_stack_rank.json").write_text(
    json.dumps(out, indent=2, allow_nan=True), encoding="utf-8"
)

for row in out:
    s = row["stats"]
    print(json.dumps({
        "name": row["name"], "n": s["n"], "avg": round(s["avg"], 3),
        "pf": round(s["pf"], 3), "skew": round(s["skew"], 3),
        "bsl": f'{s["bsl_count"]}/{s["n"]}', "bsl_upper95": round(s["bsl_upper95"], 2),
        "lt5": f'{s["lt5_count"]}/{s["n"]}', "lt5_pct": round(s["lt5_pct"], 2),
        "lt5_upper95": round(s["lt5_upper95"], 2), "risk_upper95": round(s["risk_upper95"], 2),
        "le5_count": s["le5_count"], "lt75_count": s["lt75_count"],
        "worst": round(s["worst"], 2), "loo": round(s["worst_loo"], 2),
    }))
