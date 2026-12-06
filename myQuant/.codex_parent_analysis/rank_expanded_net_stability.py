from __future__ import annotations

import ast
import os
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent / "parent1green_expanded"
P = pd.read_csv(ROOT / "positions.csv")
P["entry_time"] = pd.to_datetime(P.entry_time, errors="coerce")
P["month"] = P.entry_time.dt.strftime("%Y-%m")
MONTHS = sorted(P.month.dropna().unique())


def metrics(frame: pd.DataFrame) -> dict:
    wins = frame.loc[frame.gross_points > 0, "gross_points"].sum()
    losses = frame.loc[frame.gross_points < 0, "gross_points"].sum()
    monthly = frame.groupby("month").agg(
        n=("gross_points", "size"),
        gross=("gross_points", "sum"),
        net=("net_points", "sum"),
        ll=("large_loss", "sum"),
        bsl=("standalone_bsl", "sum"),
    ).reindex(MONTHS, fill_value=0)
    return {
        "n": len(frame),
        "gross": frame.gross_points.sum(),
        "net": frame.net_points.sum(),
        "pf": wins / abs(losses) if losses < 0 else np.inf,
        "ll_n": int(frame.large_loss.astype(bool).sum()),
        "ll_pct": frame.large_loss.astype(bool).mean(),
        "bsl_n": int(frame.standalone_bsl.astype(bool).sum()),
        "positive_net_months": int((monthly.net > 0).sum()),
        "min_month_n": int(monthly.n.min()),
        "month_n": monthly.n.to_dict(),
        "month_gross": monthly.gross.to_dict(),
        "month_net": monthly.net.to_dict(),
        "month_ll": monthly.ll.astype(int).to_dict(),
        "month_bsl": monthly.bsl.astype(int).to_dict(),
    }


single = pd.read_csv(ROOT / "single_candidates.csv")
condition = {}
single_rows = []
for row in single.itertuples(index=False):
    values = pd.to_numeric(P[row.column], errors="coerce")
    mask = values.ge(row.low) & values.lt(row.high)
    condition[row.label] = mask
    single_rows.append({"label": row.label, **metrics(P[mask])})

single_net = pd.DataFrame(single_rows)
single_net = single_net[
    (single_net.n >= 300)
    & (single_net.min_month_n >= 50)
    & (single_net.positive_net_months == len(MONTHS))
].sort_values(["ll_pct", "pf", "net"], ascending=[True, False, False])

pair = pd.read_csv(ROOT / "pair_candidates.csv")
pair_rows = []
for row in pair.itertuples(index=False):
    if row.condition_1 not in condition or row.condition_2 not in condition:
        continue
    frame = P[condition[row.condition_1] & condition[row.condition_2]]
    pair_rows.append({
        "condition_1": row.condition_1,
        "condition_2": row.condition_2,
        **metrics(frame),
    })

pair_net = pd.DataFrame(pair_rows)
pair_net = pair_net[
    (pair_net.n >= 150)
    & (pair_net.min_month_n >= 20)
    & (pair_net.positive_net_months == len(MONTHS))
].sort_values(["ll_n", "ll_pct", "pf", "net"], ascending=[True, True, False, False])

single_net.to_csv(ROOT / "net_stable_single.csv", index=False)
pair_net.to_csv(ROOT / "net_stable_pair.csv", index=False)

cols_single = ["label", "n", "gross", "net", "pf", "ll_n", "ll_pct", "bsl_n", "month_net", "month_ll"]
cols_pair = ["condition_1", "condition_2", "n", "gross", "net", "pf", "ll_n", "ll_pct", "bsl_n", "month_net", "month_ll"]
if os.environ.get("PARENT_ONLY_THIRD") != "1":
    print("NET-STABLE SINGLE", len(single_net))
    print(single_net[cols_single].head(25).to_string(index=False))
    print("\nNET-STABLE PAIR", len(pair_net))
    print(pair_net[cols_pair].head(30).to_string(index=False))

# Explore a third metric only inside the strongest five-month, higher-potential
# child.  This keeps parent/child conditioning explicit and avoids importing a
# whole-sample avoid whose sign may reverse inside the selected parent.
primary = (
    P.d_adverse_points_session_high.ge(5)
    & P.d_adverse_points_session_high.lt(15)
    & P.d_entry_ema_gap_signed.ge(.15)
    & P.d_entry_ema_gap_signed.lt(.225)
)
third_include = []
third_avoid = []
seen = set()
for label, mask in condition.items():
    if label in seen or label.startswith("session_high") or label.startswith("entry_ema_gap_signed"):
        continue
    seen.add(label)
    kept = P[primary & mask]
    s = metrics(kept)
    if s["n"] >= 100 and s["min_month_n"] >= 12 and s["positive_net_months"] == len(MONTHS):
        third_include.append({"condition": label, **s})

    removed = P[primary & mask]
    kept_avoid = P[primary & ~mask]
    rs = metrics(removed)
    ks = metrics(kept_avoid)
    if (
        15 <= rs["n"] <= 90
        and ks["n"] >= 140
        and ks["min_month_n"] >= 15
        and ks["positive_net_months"] == len(MONTHS)
    ):
        third_avoid.append({
            "avoid": label,
            "removed_n": rs["n"],
            "removed_ll": rs["ll_n"],
            "removed_net": rs["net"],
            **{f"kept_{k}": v for k, v in ks.items()},
        })

inc = pd.DataFrame(third_include).drop_duplicates("condition")
if not inc.empty:
    inc = inc.sort_values(["ll_n", "ll_pct", "pf", "net"], ascending=[True, True, False, False])
av = pd.DataFrame(third_avoid).drop_duplicates("avoid")
if not av.empty:
    av = av.sort_values(["kept_ll_n", "kept_ll_pct", "kept_pf", "kept_net"], ascending=[True, True, False, False])

print("\nTHIRD-LAYER INCLUSIONS ON SH[5,15) + EMA[.15,.225)", len(inc))
if not inc.empty:
    print(inc[["condition", "n", "gross", "net", "pf", "ll_n", "ll_pct", "bsl_n", "month_net", "month_ll"]].head(20).to_string(index=False))
print("\nTHIRD-LAYER AVOIDS ON SH[5,15) + EMA[.15,.225)", len(av))
if not av.empty:
    print(av[["avoid", "removed_n", "removed_ll", "removed_net", "kept_n", "kept_gross", "kept_net", "kept_pf", "kept_ll_n", "kept_ll_pct", "kept_bsl_n", "kept_month_net", "kept_month_ll"]].head(20).to_string(index=False))
