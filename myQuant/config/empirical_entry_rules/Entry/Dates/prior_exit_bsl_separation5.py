"""
prior_exit_bsl_separation.py  (Interactive Slice Explorer Engine - v1, purely descriptive)

PURPOSE
  Test whether the immediately-preceding trade's terminal exit reason
  (prior1_terminal_exit) separates BSL from non-BSL at the moment of entry.

  Answers the FORWARD question the anchor lens cannot:
        P(BSL | prior == X)      -- not   P(prior == X | BSL)

  Outputs:
    (A) Forward BSL rate + lift for EVERY prior exit category.
    (B) Alpha-separation panel for  prior1_terminal_exit == 'TP2'
        (MATCH / NO-MATCH complement / UNKNOWN), with gross +/- points and a
        path-level exit-family profile per bucket.

COLUMN ROLES (this file has no `terminal_exit`; it has two finer columns)
  * prior_reason_column = final_exit_norm  -> normalized terminal label.
        Used to build the PRIOR key. Lens-comparable, stable cells.
        (final_exit_norm == 'TP2'  ==  exit_pattern == 'TP1+TP2', same set.)
  * target via exit_pattern lets you SHARPEN BSL:
        final_exit_norm == 'BSL'  -> ALL BSL (bare BSL + TP1+BSL clubbed)
        exit_pattern   == 'BSL'   -> no-TP1 BSL only  = the pure bad-entry target
        TP1+BSL is "entry worked, runner reversed" -> an exit-mgmt event, not an entry one.

CONTRACT
  * BSL studied ON ITS OWN. NEVER clubbed with CTS1-H (CTS1-H is only one
    separate column in the profile).
  * Strict input contract: any declared column missing -> HARD-STOP, list columns.
  * Three-valued logic: no prior / null prior -> UNKNOWN, never folded into NO-MATCH.
  * Chronology: the prior trade closes before the current entry -> valid pre-entry field.
  * v1: descriptive only. No rule promotion, no sizing/block sim, no execution layer.

RUN (Windows PowerShell):
    python prior_exit_bsl_separation.py
"""

import sys
from pathlib import Path
from datetime import datetime, timezone
import pandas as pd

# ----------------------------------------------------------------------------
# CONFIG  - edit to match enriched_positions.csv EXACTLY. Wrong names -> hard-stop.
# ----------------------------------------------------------------------------
CONFIG = {
    "input_file":          r"enriched_positions.csv",  # path to enriched positions file
    "session_column":      "source_file",              # session boundary
    "position_id_column":  "position_id",
    "points_column":       "position_signed_points",    # signed net points per trade
    "order_column":        "entry_time",                # <-- CONFIRM: orders trades within a session (time or sequence)

    # PRIOR key: normalized terminal label (stable, lens-comparable).
    "prior_reason_column": "final_exit_norm",

    # TARGET definition (run it both ways and compare):
    #   ALL BSL          -> ("final_exit_norm", "BSL")
    #   no-TP1 BSL only  -> ("exit_pattern",    "BSL")   <- recommended for entry quality
    "target_column":       "final_exit_norm",
    "target_value":        "BSL",

    # Path-level family shown inside each panel bucket (set to prior col for terminal-only).
    "profile_column":      "exit_pattern",

    "prior_condition_value":   "TP2",            # prior identity tested in panel (B)

    # ----------------------------------------------------------------------
    # COHORT — we drill ONLY trades whose prior was TP2. Everything in (C)/(D)
    # runs inside this cohort; lift in (C)/(D) is vs the COHORT baseline (the
    # prior=TP2 BSL rate), so it answers "does this condition separate WITHIN
    # the TP2-prior population". (field is the DERIVED prior key.)
    #   If you switch prior key to exit_pattern, set value to "TP1+TP2".
    # ----------------------------------------------------------------------
    "cohort": {"field": "prior1_terminal_exit", "op": "==", "value": "TP2"},

    # ----------------------------------------------------------------------
    # (D) SCREEN — candidate entry market-conditions scanned within the cohort,
    # ranked by how sharply each separates BSL (MATCH/NO-MATCH ratio). This is
    # the breadth pass: it tells you WHICH condition to drill. Edit freely.
    # Use directional/abs field names (entry_ema_gap_abs, not entry_ema_gap).
    # Missing field -> hard-stop with column list.
    # ----------------------------------------------------------------------
    "screen": [
        {"name": "atr_high",        "field": "entry_atr",                    "op": ">=", "value": 0.50},
        {"name": "atr_extreme",     "field": "entry_atr",                    "op": ">=", "value": 0.80},
        {"name": "gap_wide",        "field": "entry_ema_gap_abs",            "op": ">=", "value": 1.00},
        {"name": "adv_vel_fast",    "field": "entry_adverse_recent_velocity","op": ">=", "value": 2.00},
        {"name": "mom_qual_high",   "field": "entry_momentum_quality",       "op": ">=", "value": 75},
        {"name": "atr_slope_up",    "field": "entry_atr_slope_points",       "op": ">=", "value": 0.10},
        {"name": "atr_slope_down",  "field": "entry_atr_slope_points",       "op": "<=", "value": -0.10},
        {"name": "adv_high_recent", "field": "entry_adverse_points_recent_high","op": ">=", "value": 9.10},
    ],

    # ----------------------------------------------------------------------
    # (C) STACK — push the winner(s) from the screen for the full spine +
    # funnel + isolated pocket, WITHIN the cohort. Start with one; add a 2nd
    # later. Operators: in | >= | > | <= | < | == | != .
    # ----------------------------------------------------------------------
    "stack": [
        {"name": "entry_stretched", "field": "entry_ema_gap_abs", "op": ">=", "value": 1.00},
    ],

    # ----------------------------------------------------------------------
    # (E) DISCRIMINATOR — open a broad two-way slice and partition it into
    # AVOID / KEEP / BORDER bands by NET PER TRADE (the cut-loss-spare-upside
    # axis). Within the slice it scores only DECISIVE outcomes (TP2 vs BSL):
    # "the move went big — did the juice peak (->BSL) or keep flowing (->TP2)".
    # It auto-discovers numeric features (no name-guessing) and ranks them by
    # how cleanly each separates net. BORDER bands are emitted as ready slice
    # defs to drill next. Iterate by appending a border's two rows to 'slice'.
    # ----------------------------------------------------------------------
    "discriminator": {
        "slice": [
            {"name": "atr_broad", "field": "entry_atr", "op": ">=", "value": 0.50},
        ],
        "positive_outcomes": ["TP2"],     # favorable decisive set
        "negative_outcomes": ["BSL"],     # adverse decisive set (un-clubbed)
        "feature_prefix":   "entry_",     # auto-scan numeric features with this prefix
        "feature_exclude":  [],           # any to skip
        "n_bands":          3,            # terciles: clean-low / border / clean-high
        "neg_margin":       0.10,         # net/trade <= -0.10 -> AVOID
        "pos_margin":       0.10,         # net/trade >= +0.10 -> KEEP
        "min_decisive":     20,           # need this many TP2+BSL in a band to judge
        "top_features":     6,            # how many ranked features to show

        # DRILLS — each opens a slice (within the cohort) and net-bands it.
        #   "by": force a split feature (else auto-pick the best net-separator).
        #   "n_bands": finer/coarser partition for that drill.
        # Iterate by adding a border band's emitted rows as a new drill 'slice'.
        "drills": [
            # 1) KEEP band (high ATR) — break finer to find a peaked sub-pocket to trim.
            {"name": "keep_highatr", "n_bands": 4,
             "slice": [{"name": "atr_gt073", "field": "entry_atr", "op": ">", "value": 0.73}]},
            # 2) slope-down pocket — band by ATR LEVEL to test slope-vs-level dominance.
            #    (drop "by" to let it auto-pick the best internal separator instead.)
            {"name": "slope_down", "n_bands": 3, "by": "entry_atr",
             "slice": [{"name": "slope_dn", "field": "entry_atr_slope_points", "op": "<=", "value": -0.10}]},
        ],
    },

    "ledger_file":             "slice_ledger.csv",
    "stack_ledger_file":       "slice_ledger_stack.csv",
    "discriminator_ledger_file": "slice_ledger_discriminator.csv",
    "unknown_density_warn_pct": 5.0,
}

ROUND = 2
UNKNOWN = "UNKNOWN"
MIN_SLICE_N = 30   # below this a bucket is too thin to judge; verdict is withheld


# ----------------------------------------------------------------------------
def warn(msg):
    """Make noise. Project requires prominent console warnings."""
    print(f"[WARN] {msg}")


def load_and_validate(cfg):
    path = Path(cfg["input_file"])
    if not path.exists():
        sys.exit(f"[HARD-STOP] input_file not found: {path.resolve()}")

    df = pd.read_csv(path, low_memory=False)

    required = [
        cfg["session_column"], cfg["position_id_column"], cfg["points_column"],
        cfg["prior_reason_column"], cfg["target_column"], cfg["profile_column"],
    ]
    # Raw fields named by cohort / screen / stack must also exist
    # (the derived prior key is built later, so it is excluded here).
    cond_lists = [cfg.get("stack", []), cfg.get("screen", [])]
    if cfg.get("cohort"):
        cond_lists.append([cfg["cohort"]])
    for clist in cond_lists:
        for cond in clist:
            if cond["field"] != "prior1_terminal_exit":
                required.append(cond["field"])
    required = list(dict.fromkeys(required))  # dedupe, keep order
    missing = [c for c in required if c not in df.columns]
    if missing:
        print("[HARD-STOP] Strict input contract violated. Missing column(s):")
        for c in missing:
            print(f"            - {c}")
        print("\nAvailable columns in the file:")
        for c in df.columns:
            print(f"            {c}")
        sys.exit(1)

    for c in (cfg["prior_reason_column"], cfg["target_column"],
              cfg["profile_column"], cfg["session_column"]):
        df[c] = df[c].astype("string").str.strip()
    df[cfg["points_column"]] = pd.to_numeric(df[cfg["points_column"]], errors="coerce")
    return df


def build_prior_feature(df, cfg):
    """Add prior1_terminal_exit (UNKNOWN where no prior / null prior reason)."""
    s, o, pr = cfg["session_column"], cfg["order_column"], cfg["prior_reason_column"]
    df = df.sort_values([s, o], kind="mergesort").reset_index(drop=True)
    df["prior1_terminal_exit"] = df.groupby(s, dropna=False)[pr].shift(1).fillna(UNKNOWN)

    tgt = cfg["target_column"]
    target_unknown = df[tgt].isna().sum()
    if target_unknown:
        warn(f"{target_unknown} trade(s) have a null {tgt}; excluded from BSL "
             f"denominators (reported, never collapsed).")
    df["_scorable"] = df[tgt].notna()
    return df


def bucket_metrics(sub, cfg, baseline_rate):
    p = sub[cfg["points_column"]]
    n = len(sub)
    bsl_n = int((sub[cfg["target_column"]] == cfg["target_value"]).sum())
    rate = (bsl_n / n * 100) if n else 0.0
    gross_pos = p[p > 0].sum()
    gross_neg = p[p < 0].sum()
    pf = (gross_pos / abs(gross_neg)) if gross_neg != 0 else float("nan")
    return {
        "universe": n,
        "bsl_count": bsl_n,
        "bsl_rate_pct": round(rate, ROUND),
        "lift_vs_baseline": round(rate / baseline_rate, ROUND) if baseline_rate else float("nan"),
        "avg_points": round(p.mean(), ROUND) if n else float("nan"),
        "gross_pos_points": round(gross_pos, ROUND),
        "gross_neg_points": round(gross_neg, ROUND),
        "profit_factor": round(pf, ROUND),
    }


def forward_rates_by_prior(df, cfg, baseline_rate):
    """(A) Forward BSL rate + lift for every prior category; UNKNOWN as its own row."""
    rows = []
    for cat, sub in df.groupby("prior1_terminal_exit", dropna=False):
        m = bucket_metrics(sub, cfg, baseline_rate)
        m["prior1_terminal_exit"] = cat
        rows.append(m)
    out = pd.DataFrame(rows).sort_values("universe", ascending=False)
    cols = ["prior1_terminal_exit", "universe", "bsl_count", "bsl_rate_pct",
            "lift_vs_baseline", "avg_points", "gross_pos_points",
            "gross_neg_points", "profit_factor"]
    return out[cols].reset_index(drop=True)


def exit_profile(sub, cfg):
    """% share of each path-level exit pattern within a bucket (divergence view)."""
    vc = sub[cfg["profile_column"]].value_counts(normalize=True) * 100
    return vc.round(ROUND).to_dict()


def alpha_separation_panel(df, cfg, baseline_rate):
    """(B) MATCH / NO-MATCH / UNKNOWN for prior1_terminal_exit == prior_condition_value."""
    val = cfg["prior_condition_value"]
    is_unknown = df["prior1_terminal_exit"] == UNKNOWN
    is_match = df["prior1_terminal_exit"] == val
    is_nomatch = (~is_unknown) & (~is_match)   # known prior, but not the tested value

    parts = {
        f"MATCH (prior=={val})": df[is_match],
        f"NO-MATCH (prior known, !={val})": df[is_nomatch],
        "UNKNOWN (no/null prior)": df[is_unknown],
    }

    panel_rows, profile_rows = [], []
    for label, sub in parts.items():
        if len(sub) == 0:
            warn(f"Empty slice: '{label}'. Separation cannot be evaluated for it.")
        m = bucket_metrics(sub, cfg, baseline_rate)
        m["bucket"] = label
        panel_rows.append(m)
        prof = exit_profile(sub, cfg)
        prof["bucket"] = label
        profile_rows.append(prof)

    panel = pd.DataFrame(panel_rows)[[
        "bucket", "universe", "bsl_count", "bsl_rate_pct", "lift_vs_baseline",
        "avg_points", "gross_pos_points", "gross_neg_points", "profit_factor"]]
    profile = pd.DataFrame(profile_rows).set_index("bucket").fillna(0.0)
    return panel, profile


def verdict(panel):
    try:
        mrow = panel.loc[panel["bucket"].str.startswith("MATCH")].iloc[0]
        nrow = panel.loc[panel["bucket"].str.startswith("NO-MATCH")].iloc[0]
    except IndexError:
        return "INCONCLUSIVE", float("nan")
    if mrow["universe"] < MIN_SLICE_N or nrow["universe"] < MIN_SLICE_N:
        warn(f"MATCH or NO-MATCH below {MIN_SLICE_N} trades; verdict withheld.")
        return "INCONCLUSIVE (thin/empty slice)", float("nan")
    match, nomatch = mrow["bsl_rate_pct"], nrow["bsl_rate_pct"]
    ratio = round(match / nomatch, ROUND) if nomatch else float("nan")
    if pd.isna(ratio):
        return "INCONCLUSIVE", ratio
    if ratio >= 1.5 or ratio <= 0.67:
        return "SEPARATES", ratio
    return "NO SEPARATION (prior likely a base-rate artifact, not a BSL precursor)", ratio


def append_ledger(cfg, df, baseline_rate, panel, sep_verdict, sep_ratio, unknown_share):
    """Immutable, append-only flat ledger row. No deletions / no edits."""
    def g(prefix, col):
        sub = panel.loc[panel["bucket"].str.startswith(prefix)]
        return sub[col].iloc[0] if len(sub) else ""

    row = {
        "run_utc": datetime.now(timezone.utc).isoformat(),
        "input_file": cfg["input_file"],
        "n_trades": len(df),
        "target_def": f"{cfg['target_column']} == {cfg['target_value']}",
        "prior_key": cfg["prior_reason_column"],
        "baseline_bsl_rate_pct": round(baseline_rate, ROUND),
        "condition": f"prior1_terminal_exit == {cfg['prior_condition_value']}",
        "match_n": g("MATCH", "universe"),
        "match_bsl_rate_pct": g("MATCH", "bsl_rate_pct"),
        "match_lift": g("MATCH", "lift_vs_baseline"),
        "nomatch_n": g("NO-MATCH", "universe"),
        "nomatch_bsl_rate_pct": g("NO-MATCH", "bsl_rate_pct"),
        "unknown_n": g("UNKNOWN", "universe"),
        "unknown_share_pct": round(unknown_share, ROUND),
        "separation_ratio_match_over_nomatch": sep_ratio,
        "verdict": sep_verdict,
        "match_gross_pos": g("MATCH", "gross_pos_points"),
        "match_gross_neg": g("MATCH", "gross_neg_points"),
    }
    ledger = Path(cfg["ledger_file"])
    pd.DataFrame([row]).to_csv(ledger, mode="a", header=not ledger.exists(), index=False)
    print(f"\n[LEDGER] appended 1 row -> {ledger.resolve()}")


# ----------------------------------------------------------------------------
# STACK (C) — push conditions; each push splits the survivors three ways.
# ----------------------------------------------------------------------------
_OPS = {
    "in": lambda s, v: s.isin(v),
    ">=": lambda s, v: s >= v, ">": lambda s, v: s > v,
    "<=": lambda s, v: s <= v, "<": lambda s, v: s < v,
    "==": lambda s, v: s == v, "!=": lambda s, v: s != v,
}
_NUMERIC_OPS = {">=", ">", "<=", "<"}


def split_three_valued(active, cond):
    """Partition `active` into UNKNOWN / NO-MATCH / MATCH for one condition.
    UNKNOWN = field null or sentinel; never folded into NO-MATCH."""
    if cond["op"] not in _OPS:
        sys.exit(f"[HARD-STOP] Unknown operator '{cond['op']}' in condition '{cond['name']}'.")
    col = active[cond["field"]]
    if cond["op"] in _NUMERIC_OPS:
        col = pd.to_numeric(col, errors="coerce")     # unparseable telemetry -> UNKNOWN
    missing = col.isna() | col.eq(UNKNOWN)
    truth = _OPS[cond["op"]](col, cond["value"])
    truth = truth.where(~missing, other=False)        # keep alignment; missing handled separately
    return {
        "UNKNOWN":  active[missing],
        "NO-MATCH": active[(~missing) & (~truth)],
        "MATCH":    active[(~missing) & (truth)],
    }


def run_screen(cohort, cfg, cohort_baseline):
    """(D) Screen candidate entry conditions within the cohort; rank by separation.
    Breadth pass — no ledger (it is a scan, not a saved slice state)."""
    screen = cfg.get("screen", [])
    if not screen or len(cohort) == 0:
        return
    print("\n" + "=" * 80)
    print("(D) MARKET-CONDITION SCREEN — within the TP2-prior cohort")
    print(f"    lift_vs_cohort is vs the cohort BSL baseline of {cohort_baseline:.2f}%")
    print("=" * 80)

    rows = []
    for cond in screen:
        parts = split_three_valued(cohort, cond)
        m, nm, unk = parts["MATCH"], parts["NO-MATCH"], parts["UNKNOWN"]
        panel = pd.DataFrame([
            {**bucket_metrics(m, cfg, cohort_baseline), "bucket": "MATCH"},
            {**bucket_metrics(nm, cfg, cohort_baseline), "bucket": "NO-MATCH"},
        ])
        v, ratio = verdict(panel)
        mp = m[cfg["points_column"]]
        rows.append({
            "name": cond["name"],
            "condition": f"{cond['field']} {cond['op']} {cond['value']}",
            "match_n": len(m),
            "match_bsl_rate_pct": round((m[cfg["target_column"]] == cfg["target_value"]).mean() * 100, ROUND) if len(m) else 0.0,
            "lift_vs_cohort": round(((m[cfg["target_column"]] == cfg["target_value"]).mean() * 100) / cohort_baseline, ROUND) if (len(m) and cohort_baseline) else float("nan"),
            "match_net_pts": round(mp.sum(), ROUND) if len(m) else 0.0,
            "match_avg": round(mp.mean(), ROUND) if len(m) else float("nan"),
            "nomatch_bsl_rate_pct": round((nm[cfg["target_column"]] == cfg["target_value"]).mean() * 100, ROUND) if len(nm) else 0.0,
            "ratio": ratio,
            "unknown_n": len(unk),
            "verdict": "thin" if len(m) < MIN_SLICE_N else ("SEP" if (not pd.isna(ratio) and (ratio >= 1.5 or ratio <= 0.67)) else "flat"),
        })

    out = pd.DataFrame(rows)
    # rank: separators first (by ratio desc), thin ones sink
    out["_rank"] = out.apply(lambda r: -1 if r["verdict"] == "thin" else (r["ratio"] if pd.notna(r["ratio"]) else 0), axis=1)
    out = out.sort_values("_rank", ascending=False).drop(columns="_rank").reset_index(drop=True)
    print(out.to_string(index=False))
    print("\n    Read: a separator has MATCH bsl_rate well above the cohort's "
          f"{cohort_baseline:.2f}% (lift > 1.5x) AND a clearly more-negative match_net_pts")
    print("    than the cohort. 'thin' = MATCH below {} trades (don't trust).".format(MIN_SLICE_N))
    thin = out[out["verdict"] == "thin"]
    if len(thin):
        warn(f"{len(thin)} screened condition(s) had a thin MATCH (<{MIN_SLICE_N}); verdict withheld.")


def run_stack(scored, cfg, baseline_rate, root_label="ROOT (scorable)"):
    """Push the stack in order. Report the spine at each push; carry MATCH forward.
    `baseline_rate` is the reference for lift (pass the cohort rate when drilling)."""
    stack = cfg.get("stack", [])
    if not stack:
        return
    print("\n" + "=" * 80)
    print("(C) CONDITION STACK — pushed WITHIN the cohort; lift is vs cohort baseline")
    print("=" * 80)

    active = scored
    funnel = [(root_label, len(active),
               int((active[cfg["target_column"]] == cfg["target_value"]).sum()))]

    for i, cond in enumerate(stack, start=1):
        label = f"{cond['name']}: {cond['field']} {cond['op']} {cond['value']}"
        print(f"\nPUSH {i} — {label}")
        if len(active) == 0:
            warn("No survivors remain to slice. Stack halted.")
            break

        parts = split_three_valued(active, cond)
        rows, profiles = [], []
        for state in ("MATCH", "NO-MATCH", "UNKNOWN"):
            sub = parts[state]
            m = bucket_metrics(sub, cfg, baseline_rate)
            m["bucket"] = state
            rows.append(m)
            prof = exit_profile(sub, cfg); prof["bucket"] = state
            profiles.append(prof)

        panel = pd.DataFrame(rows)[[
            "bucket", "universe", "bsl_count", "bsl_rate_pct", "lift_vs_baseline",
            "avg_points", "gross_pos_points", "gross_neg_points", "profit_factor"]]
        print(panel.to_string(index=False))

        unk = parts["UNKNOWN"]
        unk_share = len(unk) / len(active) * 100 if len(active) else 0.0
        if unk_share > cfg["unknown_density_warn_pct"]:
            warn(f"PUSH {i}: UNKNOWN density {unk_share:.2f}% on '{cond['field']}'.")
        if len(parts["MATCH"]) == 0:
            warn(f"PUSH {i}: empty MATCH — condition removed all survivors.")

        v, ratio = verdict(panel)
        print(f"    SEPARATION READ (MATCH vs NO-MATCH): ratio = {ratio} -> {v}")

        prof_df = pd.DataFrame(profiles).set_index("bucket").fillna(0.0)
        print("    Path-level exit profile within each bucket (% of bucket):")
        print(prof_df.round(ROUND).to_string())

        append_stack_ledger(cfg, i, label, panel, v, ratio, unk_share)

        active = parts["MATCH"]   # carry survivors forward; UNKNOWN/NO-MATCH parked
        funnel.append((f"after push {i} ({cond['name']})", len(active),
                       int((active[cfg["target_column"]] == cfg["target_value"]).sum())))

    # Funnel + descriptive read-out of the isolated pocket (final MATCH survivors).
    print("\n  STACK FUNNEL (MATCH survivor path):")
    print("    stage                                    n      bsl   bsl_rate%")
    for name, n, bsl in funnel:
        rate = (bsl / n * 100) if n else 0.0
        print(f"    {name:<40} {n:>6} {bsl:>6}   {rate:>7.2f}")

    if len(active):
        p = active[cfg["points_column"]]
        gpos, gneg = round(p[p > 0].sum(), ROUND), round(p[p < 0].sum(), ROUND)
        net = round(p.sum(), ROUND)
        bsl_n = int((active[cfg["target_column"]] == cfg["target_value"]).sum())
        print("\n  ISOLATED POCKET (survived ALL conditions) — descriptive only, no block simulated:")
        print(f"    trades={len(active)}  bsl={bsl_n} ({bsl_n/len(active)*100:.2f}%, "
              f"{(bsl_n/len(active)*100)/baseline_rate:.2f}x baseline)")
        print(f"    gross_pos={gpos}  gross_neg={gneg}  net={net}  "
              f"avg={round(p.mean(), ROUND)}")
        print("    Read: gross_neg is loss-in-pocket, gross_pos is profit-in-pocket. "
              "If net is strongly negative the pocket is a candidate to study, not yet a rule.")
    else:
        warn("Isolated pocket is empty after the full stack.")


def append_stack_ledger(cfg, push_idx, label, panel, sep_verdict, sep_ratio, unk_share):
    """Immutable, append-only ledger row per push."""
    def g(prefix, col):
        sub = panel.loc[panel["bucket"].str.startswith(prefix)]
        return sub[col].iloc[0] if len(sub) else ""
    row = {
        "run_utc": datetime.now(timezone.utc).isoformat(),
        "input_file": cfg["input_file"],
        "target_def": f"{cfg['target_column']} == {cfg['target_value']}",
        "scope": "STACK",
        "push_index": push_idx,
        "condition": label,
        "match_n": g("MATCH", "universe"),
        "match_bsl_rate_pct": g("MATCH", "bsl_rate_pct"),
        "match_lift": g("MATCH", "lift_vs_baseline"),
        "match_net_pos": g("MATCH", "gross_pos_points"),
        "match_net_neg": g("MATCH", "gross_neg_points"),
        "nomatch_n": g("NO-MATCH", "universe"),
        "nomatch_bsl_rate_pct": g("NO-MATCH", "bsl_rate_pct"),
        "unknown_n": g("UNKNOWN", "universe"),
        "unknown_share_pct": round(unk_share, ROUND),
        "separation_ratio_match_over_nomatch": sep_ratio,
        "verdict": sep_verdict,
    }
    ledger = Path(cfg["stack_ledger_file"])
    pd.DataFrame([row]).to_csv(ledger, mode="a", header=not ledger.exists(), index=False)


# ----------------------------------------------------------------------------
# (E) DISCRIMINATOR — partition a slice into AVOID/KEEP/BORDER bands by net.
# ----------------------------------------------------------------------------
def discover_numeric_features(df, cfg):
    d = cfg["discriminator"]
    pref, excl = d.get("feature_prefix", "entry_"), set(d.get("feature_exclude", []))
    reserved = {cfg["target_column"], cfg["points_column"], cfg["profile_column"]}
    feats = []
    for c in df.columns:
        if not c.startswith(pref) or c in excl or c in reserved:
            continue
        s = pd.to_numeric(df[c], errors="coerce")
        if s.notna().sum() >= d["min_decisive"] and s.nunique(dropna=True) >= d["n_bands"]:
            feats.append(c)
    return feats


def _band_stats(sub, band_label, cfg, edges=None):
    d = cfg["discriminator"]
    pos, neg = set(d["positive_outcomes"]), set(d["negative_outcomes"])
    tcol, pcol = cfg["target_column"], cfg["points_column"]
    is_pos, is_neg = sub[tcol].isin(pos), sub[tcol].isin(neg)
    dec = int(is_pos.sum() + is_neg.sum())
    p = sub[pcol]
    npt = round(p.mean(), ROUND) if len(sub) else float("nan")
    return {
        "band": band_label,
        "edges": edges,
        "n": len(sub),
        "decisive": dec,
        "bad_decisive_pct": round(int(is_neg.sum()) / dec * 100, ROUND) if dec else float("nan"),
        "bsl": int(is_neg.sum()),
        "tp2": int(is_pos.sum()),
        "net": round(p.sum(), ROUND),
        "net_per_trade": npt,
        "label": classify_band(npt, cfg, dec),
    }


def classify_band(npt, cfg, dec):
    d = cfg["discriminator"]
    if pd.isna(npt) or dec < d["min_decisive"]:
        return "thin"
    if npt <= -d["neg_margin"]:
        return "AVOID"
    if npt >= d["pos_margin"]:
        return "KEEP"
    return "BORDER"


def band_table(slice_df, feature, cfg, n_bands=None):
    """Quantile-band a feature within the slice; UNKNOWN (NaN) kept separate."""
    nb = n_bands or cfg["discriminator"]["n_bands"]
    s = pd.to_numeric(slice_df[feature], errors="coerce")
    known = slice_df[s.notna()]
    vals = s[s.notna()]
    if len(known) < cfg["discriminator"]["min_decisive"]:
        return None
    try:
        bands = pd.qcut(vals, nb, duplicates="drop")
    except Exception:
        return None
    if bands.cat.categories.size < 2:
        return None
    rows = []
    for cat in bands.cat.categories:
        sub = known[bands.values == cat]
        rows.append(_band_stats(sub, f"({cat.left:.2f}, {cat.right:.2f}]", cfg,
                                edges=(round(cat.left, ROUND), round(cat.right, ROUND))))
    unk = slice_df[s.isna()]
    if len(unk):
        rows.append(_band_stats(unk, "UNKNOWN", cfg, edges=None))
    return pd.DataFrame(rows)


def partition_and_report(sl, slice_label, cfg, force_feature=None, n_bands=None):
    """Partition one slice into net-banded AVOID/KEEP/BORDER bands and ledger it."""
    d = cfg["discriminator"]
    if len(sl) < d["min_decisive"]:
        warn(f"Slice '{slice_label}' too thin to discriminate (n={len(sl)})."); return

    base = _band_stats(sl, "SLICE", cfg)
    print(f"\n  SLICE: {slice_label}")
    print(f"  n={base['n']}  decisive(TP2+BSL)={base['decisive']}  "
          f"bad_decisive={base['bad_decisive_pct']}%  net={base['net']}  "
          f"net/trade={base['net_per_trade']}  -> {base['label']}")

    if force_feature and force_feature not in sl.columns:
        warn(f"Forced feature '{force_feature}' not in slice; falling back to auto-rank.")
        force_feature = None

    if force_feature:
        top = force_feature
        bt = band_table(sl, top, cfg, n_bands=n_bands)
        if bt is None:
            warn(f"Forced feature '{force_feature}' could not be banded (thin/constant)."); return
        print(f"  SPLIT BY (forced): {top}")
    else:
        ranked, tables = [], {}
        for f in discover_numeric_features(sl, cfg):
            bt = band_table(sl, f, cfg, n_bands=n_bands)
            if bt is None:
                continue
            judged = bt[(bt["band"] != "UNKNOWN") & (bt["decisive"] >= d["min_decisive"])]
            if len(judged) < 2:
                continue
            spread = round(judged["net_per_trade"].max() - judged["net_per_trade"].min(), ROUND)
            worst = judged.loc[judged["net_per_trade"].idxmin()]
            ranked.append({"feature": f, "net_spread": spread, "worst_band": worst["band"],
                           "worst_net_per_trade": worst["net_per_trade"],
                           "worst_bad_decisive_pct": worst["bad_decisive_pct"], "worst_n": worst["n"]})
            tables[f] = bt
        if not ranked:
            warn("No feature produced >=2 judgeable bands."); return
        rank_df = pd.DataFrame(ranked).sort_values("net_spread", ascending=False).reset_index(drop=True)
        print(f"  FEATURE RANKING (by net/trade spread; top {d['top_features']}):")
        print(rank_df.head(d["top_features"]).to_string(index=False))
        top = rank_df.iloc[0]["feature"]
        bt = tables[top]
        print(f"  TOP SPLITTER: {top}")

    print(bt[["band", "n", "decisive", "bad_decisive_pct", "bsl", "tp2",
              "net", "net_per_trade", "label"]].to_string(index=False))

    borders = bt[(bt["label"] == "BORDER") & (bt["edges"].notna())]
    if len(borders):
        print("  DRILL NEXT — paste a BORDER band's rows into a drill 'slice':")
        for _, b in borders.iterrows():
            lo, hi = b["edges"]
            print(f"    # border {b['band']} (n={b['n']}, net/trade={b['net_per_trade']})")
            print(f"    {{\"name\":\"{top}_gt\",\"field\":\"{top}\",\"op\":\">\",\"value\":{lo}}},")
            print(f"    {{\"name\":\"{top}_le\",\"field\":\"{top}\",\"op\":\"<=\",\"value\":{hi}}},")

    led = Path(cfg["discriminator_ledger_file"])
    out = bt.copy()
    out.insert(0, "slice", slice_label)
    out.insert(1, "splitter", top)
    out.insert(0, "run_utc", datetime.now(timezone.utc).isoformat())
    out.drop(columns=["edges"]).to_csv(led, mode="a", header=not led.exists(), index=False)
    print(f"  [LEDGER] {len(out)} band row(s) -> {led.name}")


def run_discriminator(cohort, cfg):
    d = cfg.get("discriminator")
    if not d:
        return
    print("\n" + "=" * 80)
    print("(E) DISCRIMINATOR — net-banded partition(s); AVOID/KEEP/BORDER by net/trade")
    print("=" * 80)

    drills = d.get("drills") or [{"name": "open", "slice": d.get("slice", [])}]
    for drill in drills:
        sl, path = cohort, []
        for cond in drill.get("slice", []):
            sl = split_three_valued(sl, cond)["MATCH"]
            path.append(f"{cond['field']} {cond['op']} {cond['value']}")
        label = f"{drill.get('name', 'drill')} [{' & '.join(path) if path else '(cohort)'}]"
        partition_and_report(sl, label, cfg,
                             force_feature=drill.get("by"),
                             n_bands=drill.get("n_bands"))


# ----------------------------------------------------------------------------
def main():
    cfg = CONFIG
    if "order_column" not in cfg:
        sys.exit("[HARD-STOP] CONFIG missing 'order_column' (sequences trades within a session).")

    df = load_and_validate(cfg)
    df = build_prior_feature(df, cfg)

    scored = df[df["_scorable"]].copy()
    if scored.empty:
        sys.exit("[HARD-STOP] No scorable trades (target column all null).")

    baseline_rate = (scored[cfg["target_column"]] == cfg["target_value"]).mean() * 100
    unknown_share = (scored["prior1_terminal_exit"] == UNKNOWN).mean() * 100
    if unknown_share > cfg["unknown_density_warn_pct"]:
        warn(f"High UNKNOWN density on prior1_terminal_exit: {unknown_share:.2f}% of "
             f"trades have no usable prior. Interpret with care.")

    print("=" * 80)
    print(f"TARGET (un-clubbed): {cfg['target_column']} == '{cfg['target_value']}'")
    print(f"PRIOR key: {cfg['prior_reason_column']}    PROFILE: {cfg['profile_column']}")
    print(f"Scorable trades: {len(scored)}   Baseline BSL rate: {baseline_rate:.2f}%   "
          f"UNKNOWN prior share: {unknown_share:.2f}%")
    print("=" * 80)

    print("\n(A) FORWARD BSL RATE + LIFT BY PRIOR EXIT CATEGORY")
    print(forward_rates_by_prior(scored, cfg, baseline_rate).to_string(index=False))

    print(f"\n(B) ALPHA-SEPARATION PANEL  -  prior1_terminal_exit == '{cfg['prior_condition_value']}'")
    panel, profile = alpha_separation_panel(scored, cfg, baseline_rate)
    print(panel.to_string(index=False))
    print("\n    Path-level exit profile within each bucket (% of bucket):")
    print(profile.round(ROUND).to_string())

    v, ratio = verdict(panel)
    print(f"\n    SEPARATION READ: MATCH/NO-MATCH BSL-rate ratio = {ratio} -> {v}")

    append_ledger(cfg, scored, baseline_rate, panel, v, ratio, unknown_share)

    # ---- Lock the cohort (prior == TP2) and drill inside it -----------------
    coh = cfg.get("cohort")
    cohort = split_three_valued(scored, coh)["MATCH"] if coh else scored
    if len(cohort) == 0:
        sys.exit("[HARD-STOP] Cohort is empty — check the cohort condition/value.")
    cohort_baseline = (cohort[cfg["target_column"]] == cfg["target_value"]).mean() * 100
    cohort_label = f"COHORT ({coh['field']} {coh['op']} {coh['value']})" if coh else "ROOT (scorable)"

    print("\n" + "=" * 80)
    print(f"DRILL COHORT: {cohort_label}")
    print(f"  cohort trades: {len(cohort)}   cohort BSL: "
          f"{int((cohort[cfg['target_column']] == cfg['target_value']).sum())} "
          f"({cohort_baseline:.2f}%)   global baseline: {baseline_rate:.2f}%")
    print("=" * 80)

    run_screen(cohort, cfg, cohort_baseline)
    run_stack(cohort, cfg, cohort_baseline, root_label=cohort_label)
    run_discriminator(cohort, cfg)

    print("\nDone. (Descriptive only - no rule was promoted.)")


if __name__ == "__main__":
    main()
