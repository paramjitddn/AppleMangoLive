from pathlib import Path
import json
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")
POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used", "entry_decision_id",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last5", "atr_pct_change_last3", "ema_fast_slope_points", "ema_slow_slope_points",
    "ema_gap_slope_points", "momentum_quality", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high", "adverse_per_minute_last10",
    "adverse_per_trade_last5",
]
EXTRA_COLS = ["entry_decision_id", "ema_gap_delta_last5", "momentum_delta_last3", "green_ticks"]
df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
extra = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=EXTRA_COLS)
df = df.merge(extra, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["entry_time_seconds"] = df.entry_time.dt.hour*3600 + df.entry_time.dt.minute*60 + df.entry_time.dt.second
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")

def stats(mask):
    d = df.loc[mask & df.points.notna()].copy()
    y = d.points.to_numpy(float)
    gain, loss = y[y>0].sum(), -y[y<0].sum()
    std = y.std(ddof=1) if len(y)>1 else np.nan
    sk = 0 if len(y)<3 or std==0 else len(y)/((len(y)-1)*(len(y)-2))*np.sum(((y-y.mean())/std)**3)
    fn = d.groupby("source_file").points.sum()
    return {
        "positions": len(d), "files": d.source_file.nunique(), "net_points": y.sum(), "avg_points": y.mean(),
        "median_points": np.median(y), "pf": gain/loss if loss else np.inf, "win_rate_pct": (y>0).mean()*100,
        "skew": sk, "p10": np.quantile(y,.10), "p90": np.quantile(y,.90), "tp2_pct": (d.terminal_class=="TP2").mean()*100,
        "positive_file_pct": (fn>0).mean()*100, "worst_loo_net": y.sum()-fn.max(),
        "months": d.groupby("month").points.agg(["size","sum","mean"]).to_dict(orient="index"),
        "sides": d.groupby(d.side.fillna("MISSING")).points.agg(["size","sum","mean"]).to_dict(orient="index"),
        "terminal": d.terminal_class.value_counts().to_dict(),
    }

def bootstrap(mask, iterations=5000, seed=8841):
    d = df.loc[mask & df.points.notna(), ["source_file","points"]]
    groups = [g.points.to_numpy(float) for _,g in d.groupby("source_file")]
    rng=np.random.default_rng(seed)
    means=np.empty(iterations)
    for i in range(iterations):
        picked=rng.integers(0,len(groups),len(groups))
        values=np.concatenate([groups[j] for j in picked])
        means[i]=values.mean()
    return {"mean_low95":np.quantile(means,.025),"mean_high95":np.quantile(means,.975),"p_mean_positive":(means>0).mean()}

vel = pd.to_numeric(df.adverse_recent_velocity, errors="coerce")
mom = pd.to_numeric(df.momentum_delta_last3, errors="coerce")
parent = vel.ge(-24) & vel.lt(-22)
child = parent & mom.ge(20) & mom.lt(30)

print("PARENT")
print(json.dumps({**stats(parent),"bootstrap":bootstrap(parent)},indent=2,default=float))
print("\nCHILD_MOM_20")
print(json.dumps({**stats(child),"bootstrap":bootstrap(child)},indent=2,default=float))

print("\nMOMENTUM_SIBLINGS")
sibling_rows=[]
for value in sorted(mom[parent].dropna().unique()):
    m=parent & mom.eq(value)
    if m.sum()<8: continue
    s=stats(m)
    sibling_rows.append({"momentum":value,**{k:s[k] for k in ["positions","files","net_points","avg_points","median_points","pf","win_rate_pct","skew","tp2_pct","worst_loo_net"]}})
print(pd.DataFrame(sibling_rows).to_string(index=False))

# Velocity-boundary robustness for the exact momentum child.
print("\nCHILD_BOUNDARY_ROBUSTNESS")
rob=[]
for low in (-24.4,-24.2,-24.0,-23.8,-23.6):
    for high in (-22.4,-22.2,-22.0,-21.8,-21.6):
        if high<=low: continue
        m=vel.ge(low)&vel.lt(high)&mom.ge(20)&mom.lt(30)
        s=stats(m)
        if s["positions"]<20: continue
        rob.append({"low":low,"high":high,**{k:s[k] for k in ["positions","files","net_points","avg_points","pf","skew","worst_loo_net"]}})
print(pd.DataFrame(rob).sort_values(["low","high"]).to_string(index=False))

# Current-rule overlap.
slope=pd.to_numeric(df.entry_atr_slope_num,errors="coerce")
ema=pd.to_numeric(df.entry_ema_gap_signed_num,errors="coerce")
atr=pd.to_numeric(df.atr,errors="coerce")
recent=pd.to_numeric(df.adverse_points_recent_high,errors="coerce")
session=pd.to_numeric(df.adverse_points_session_high,errors="coerce")
old_neg=slope.ge(-.03)&slope.lt(-.02)&ema.ge(0)&ema.lt(.05)&atr.ge(.30)&atr.lt(.40)&recent.ge(4)
old_pos=slope.ge(0)&slope.lt(.01)&ema.ge(.05)&ema.lt(.10)&atr.ge(.30)&atr.lt(.40)&session.ge(50)&session.lt(100)
print("\nOVERLAP",json.dumps({
    "parent_old_neg":int((parent&old_neg).sum()),"parent_old_pos":int((parent&old_pos).sum()),
    "child_old_neg":int((child&old_neg).sum()),"child_old_pos":int((child&old_pos).sum()),
}))

# Tertiary one-dimensional bands within the child, for the next iteration only.
TERTIARY=[
    "atr","entry_atr_slope_num","entry_ema_gap_signed_num","seconds_since_last_entry","ema_gap_slope_points",
    "ema_gap_delta_last5","momentum_quality","adverse_points_recent_high","adverse_points_session_high",
    "adverse_per_minute_last10","adverse_per_trade_last5","green_ticks","entry_time_seconds",
]
rows=[]
for metric in TERTIARY:
    x=pd.to_numeric(df.loc[child,metric],errors="coerce").dropna()
    if x.nunique()<3: continue
    edges=np.unique(np.quantile(x,np.linspace(0,1,5))) if x.nunique()>8 else np.r_[np.sort(x.unique()),np.nextafter(x.max(),np.inf)]
    for i in range(len(edges)-1):
        low,high=edges[i],edges[i+1]
        m=child & pd.to_numeric(df[metric],errors="coerce").ge(low)&pd.to_numeric(df[metric],errors="coerce").lt(high)
        if m.sum()<12: continue
        s=stats(m)
        if s["pf"]<1.5 or s["net_points"]<=0 or s["worst_loo_net"]<=0: continue
        rows.append({"metric":metric,"low":low,"high":high,**{k:s[k] for k in ["positions","files","net_points","avg_points","median_points","pf","win_rate_pct","skew","tp2_pct","worst_loo_net"]}})
print("\nTERTIARY_CANDIDATES")
ter=pd.DataFrame(rows)
if len(ter): print(ter.sort_values(["skew","avg_points"],ascending=[False,False]).to_string(index=False))

Path("final_candidate.json").write_text(json.dumps({"parent":stats(parent),"child":stats(child)},indent=2,default=float),encoding="utf-8")
