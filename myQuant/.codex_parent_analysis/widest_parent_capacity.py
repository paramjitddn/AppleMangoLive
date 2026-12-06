import pandas as pd

import broad_parent_childability as b


d = b.load()
b.BASELINE = b.stats(d, pd.Series(True, index=d.index))

parents = {
    "Signed EMA gap [.325,.475)": ("entry_ema_gap_signed_num", 0.325, 0.475),
    "Recent velocity [-26,-18)": ("adverse_recent_velocity", -26.0, -18.0),
    "Adverse/minute [-22.5,-17.5)": ("adverse_per_minute_last10", -22.5, -17.5),
    "ATR delta5 [-.010,.005)": ("atr_delta_last5", -0.010, 0.005),
    "EMA gap delta5 [.45,.70)": ("ema_gap_delta_last5", 0.45, 0.70),
    "Entry spacing [45,80)": ("seconds_since_last_entry", 45.0, 80.0),
}

summaries = []
children_out = []
axes_out = []
for name, (metric, low, high) in parents.items():
    pmask = b.mask_between(d, metric, low, high)
    parent = b.stats(d, pmask)
    children, axes, concentration = b.child_capacity(d, metric, low, high)
    strict = children[
        children.promising
        & children.loss5_pct.le(b.BASELINE["loss5_pct"])
    ].copy()
    strict["parent"] = name
    axes_strict = strict.groupby("axis").size() if not strict.empty else pd.Series(dtype=int)
    summaries.append(
        {
            "name": name,
            "metric": metric,
            "low": low,
            "high": high,
            **parent,
            "strict_children": int(len(strict)),
            "strict_axes": int(len(axes_strict)),
            "multi_strict_axes": int((axes_strict >= 2).sum()),
            "positive_skew_strict": int((strict["skew"] > 0).sum()),
            **concentration,
        }
    )
    children_out.append(strict)
    aa = axes.copy()
    aa["parent"] = name
    aa["strict_bins"] = aa.axis.map(axes_strict).fillna(0).astype(int)
    axes_out.append(aa)

summary = pd.DataFrame(summaries)
children = pd.concat(children_out, ignore_index=True)
axes = pd.concat(axes_out, ignore_index=True)
summary.to_json(".codex_parent_analysis/widest_parent_capacity_summary.json", orient="records", indent=2)
children.to_json(".codex_parent_analysis/widest_parent_capacity_children.json", orient="records", indent=2)
axes.to_json(".codex_parent_analysis/widest_parent_capacity_axes.json", orient="records", indent=2)

print(summary.to_string(index=False))
for name in parents:
    print(f"\n### {name}")
    ax = axes[axes.parent.eq(name)].sort_values(["strict_bins", "promising_bins", "positive_bins"], ascending=False)
    print(ax.head(8).to_string(index=False))
    chosen_axes = ax[ax.strict_bins.ge(2)].head(3).axis.tolist()
    example = children[children.parent.eq(name) & children.axis.isin(chosen_axes)]
    print(example.sort_values(["axis", "low"])[["axis", "low", "high", "n", "avg", "pf", "skew", "bsl_pct", "large_pct", "loss5_pct", "worst_loo"]].to_string(index=False))
