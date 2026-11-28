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
from itertools import combinations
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
    # (E) COMBO SCAN — exhaustive bucketed combinations inside the TP2-prior
    # cohort. This is the BSL separation workhorse for: prior TP2 +
    # entry_ema_gap_abs + ATR + direction + slope. It writes a full CSV and
    # prints only the best-ranked rows to keep console output readable.
    #
    # Core dimensions are required: entry_ema_gap_abs, entry_atr, direction,
    # and at least one slope dimension. Direction is derived from a signed EMA
    # gap column if available, or from a categorical direction column.
    # ----------------------------------------------------------------------
    "combo_scan": {
        "enabled": True,
        "out_file": "prior_tp2_bsl_combo_scan.csv",
        "ledger_file": "slice_ledger_combo.csv",
        "top_n_print": 60,
        "min_match_n": 30,
        "max_depth": 5,

        "gap_abs_field": "entry_ema_gap_abs",
        "atr_field": "entry_atr",

        # Used to derive direction. First existing column wins. Numeric signed
        # gap: >0 FAST_ABOVE_SLOW, <0 FAST_BELOW_SLOW, near 0 FLAT.
        # Categorical direction columns are normalized into UP/DOWN/FLAT style.
        "direction_candidates": [
            "entry_ema_gap",
            "ema_gap",
            "entry_ema_gap_points",
            "entry_ema_fast_minus_slow",
            "ema_fast_minus_slow",
            "entry_ema_direction",
            "ema_direction",
            "entry_direction",
            "entry_ema_alignment",
        ],

        # Slopes: all available slope dimensions are included. At least one is
        # required, otherwise the script hard-stops because slope was requested.
        "slope_candidates": {
            "atr_slope": ["entry_atr_slope_points", "atr_slope_points"],
            "ema_gap_slope": ["entry_ema_gap_slope_points", "ema_gap_slope_points"],
            "ema_fast_slope": ["entry_ema_fast_slope_points", "ema_fast_slope_points"],
        },

        # Buckets intentionally mirror the already-observed decision bands.
        "gap_abs_bins": [
            [-999999, 0.20, "GAP_<0.20"],
            [0.20, 0.40, "GAP_0.20_0.40"],
            [0.40, 0.60, "GAP_0.40_0.60"],
            [0.60, 0.80, "GAP_0.60_0.80"],
            [0.80, 1.00, "GAP_0.80_1.00"],
            [1.00, 999999, "GAP_>=1.00"],
        ],
        "atr_bins": [
            [-999999, 0.20, "ATR_<0.20"],
            [0.20, 0.30, "ATR_0.20_0.30"],
            [0.30, 0.50, "ATR_0.30_0.50"],
            [0.50, 0.80, "ATR_0.50_0.80"],
            [0.80, 999999, "ATR_>=0.80"],
        ],
        "slope_bins": [
            [-999999, -0.10, "SLOPE_DOWN_<=-0.10"],
            [-0.10, 0.10, "SLOPE_FLAT_-0.10_0.10"],
            [0.10, 999999, "SLOPE_UP_>=0.10"],
        ],
    },

    "ledger_file":             "slice_ledger.csv",
    "stack_ledger_file":       "slice_ledger_stack.csv",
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
# COMBO SCAN (E) — prior TP2 + market-condition combinations for BSL risk.
# ----------------------------------------------------------------------------
def _first_existing_column(df, candidates):
    for c in candidates:
        if c in df.columns:
            return c
    return None


def _require_combo_column(df, col, role):
    if not col or col not in df.columns:
        print(f"[HARD-STOP] Combo scan needs {role} column, but it was not found.")
        print("\nAvailable columns in the file:")
        for c in df.columns:
            print(f"            {c}")
        sys.exit(1)


def _bucket_from_bins(series, bins, unknown_label=UNKNOWN):
    """Return a string Series using [lo, hi) buckets; last high is effectively infinity."""
    x = pd.to_numeric(series, errors="coerce")
    out = pd.Series(unknown_label, index=series.index, dtype="string")
    for lo, hi, label in bins:
        mask = x.notna() & (x >= lo) & (x < hi)
        out.loc[mask] = label
    return out.fillna(unknown_label).astype("string")


def _normalize_direction_value(v):
    if pd.isna(v):
        return UNKNOWN
    s = str(v).strip().upper()
    if not s or s in {"NAN", "NONE", "NULL", UNKNOWN}:
        return UNKNOWN
    # Common positive / fast-above / up labels.
    if any(tok in s for tok in ["FAST_ABOVE", "ABOVE", "UP", "BULL", "POS", "LONG"]):
        return "DIR_FAST_ABOVE_SLOW"
    # Common negative / fast-below / down labels.
    if any(tok in s for tok in ["FAST_BELOW", "BELOW", "DOWN", "BEAR", "NEG", "SHORT"]):
        return "DIR_FAST_BELOW_SLOW"
    if any(tok in s for tok in ["FLAT", "NEUTRAL", "ZERO", "EQUAL", "SIDEWAYS"]):
        return "DIR_FLAT"
    return f"DIR_{s}"


def _derive_direction(df, cfg):
    combo = cfg.get("combo_scan", {})
    src = _first_existing_column(df, combo.get("direction_candidates", []))
    _require_combo_column(df, src, "direction source (signed EMA gap or categorical direction)")

    raw = df[src]
    num = pd.to_numeric(raw, errors="coerce")
    if num.notna().sum() >= max(1, int(len(raw) * 0.50)):
        out = pd.Series(UNKNOWN, index=df.index, dtype="string")
        # Very small values are not informative as direction.
        out.loc[num > 0.000001] = "DIR_FAST_ABOVE_SLOW"
        out.loc[num < -0.000001] = "DIR_FAST_BELOW_SLOW"
        out.loc[num.abs() <= 0.000001] = "DIR_FLAT"
        return out.fillna(UNKNOWN).astype("string"), src

    return raw.map(_normalize_direction_value).astype("string"), src


def build_combo_features(cohort, cfg):
    """Create bucketed combo dimensions inside the prior-TP2 cohort.

    Required dimensions:
      - entry_ema_gap_abs bucket
      - entry_atr bucket
      - direction bucket
      - at least one slope bucket
    """
    combo = cfg.get("combo_scan", {})
    work = cohort.copy()

    gap_col = combo.get("gap_abs_field", "entry_ema_gap_abs")
    atr_col = combo.get("atr_field", "entry_atr")
    _require_combo_column(work, gap_col, "entry_ema_gap_abs")
    _require_combo_column(work, atr_col, "entry_atr")

    work["combo_gap_abs_bucket"] = _bucket_from_bins(work[gap_col], combo["gap_abs_bins"])
    work["combo_atr_bucket"] = _bucket_from_bins(work[atr_col], combo["atr_bins"])

    direction, direction_src = _derive_direction(work, cfg)
    work["combo_direction"] = direction

    dims = ["combo_gap_abs_bucket", "combo_atr_bucket", "combo_direction"]
    audit = {
        "gap_abs_field": gap_col,
        "atr_field": atr_col,
        "direction_field": direction_src,
        "slope_fields": [],
    }

    for slope_name, candidates in combo.get("slope_candidates", {}).items():
        src = _first_existing_column(work, candidates)
        if not src:
            continue
        out_col = f"combo_{slope_name}_bucket"
        work[out_col] = _bucket_from_bins(work[src], combo["slope_bins"])
        dims.append(out_col)
        audit["slope_fields"].append(src)

    if len(audit["slope_fields"]) == 0:
        print("[HARD-STOP] Combo scan needs at least one slope column, but none was found.")
        print("Checked slope candidates:")
        for k, vals in combo.get("slope_candidates", {}).items():
            print(f"            {k}: {vals}")
        print("\nAvailable columns in the file:")
        for c in work.columns:
            print(f"            {c}")
        sys.exit(1)

    return work, dims, audit


def _combo_condition_text(dims, values):
    parts = []
    for d, v in zip(dims, values):
        clean_d = d.replace("combo_", "")
        parts.append(f"{clean_d}={v}")
    return " AND ".join(parts)


def _session_stats(sub, cfg):
    sess_col = cfg["session_column"]
    pts_col = cfg["points_column"]
    if sess_col not in sub.columns or len(sub) == 0:
        return 0, float("nan")
    by_sess = sub.groupby(sess_col, dropna=False)[pts_col].sum()
    sessions = int(by_sess.shape[0])
    pos_pct = round((by_sess > 0).mean() * 100, ROUND) if sessions else float("nan")
    return sessions, pos_pct


def _combo_group_metrics(match, nomatch, unknown, cfg, cohort_baseline, cohort_bsl_n, cohort_n):
    p = match[cfg["points_column"]]
    bsl = int((match[cfg["target_column"]] == cfg["target_value"]).sum())
    n = len(match)
    rate = (bsl / n * 100) if n else 0.0
    nomatch_rate = ((nomatch[cfg["target_column"]] == cfg["target_value"]).mean() * 100) if len(nomatch) else 0.0
    ratio = round(rate / nomatch_rate, ROUND) if nomatch_rate else float("nan")
    gross_pos = p[p > 0].sum()
    gross_neg = p[p < 0].sum()
    pf = (gross_pos / abs(gross_neg)) if gross_neg != 0 else float("nan")
    sessions, pos_session_pct = _session_stats(match, cfg)
    return {
        "match_n": n,
        "match_sessions": sessions,
        "match_positive_session_pct": pos_session_pct,
        "match_bsl_count": bsl,
        "match_bsl_rate_pct": round(rate, ROUND),
        "lift_vs_tp2_cohort": round(rate / cohort_baseline, ROUND) if cohort_baseline else float("nan"),
        "bsl_coverage_of_tp2_bsl_pct": round(bsl / cohort_bsl_n * 100, ROUND) if cohort_bsl_n else float("nan"),
        "trade_coverage_of_tp2_pct": round(n / cohort_n * 100, ROUND) if cohort_n else float("nan"),
        "match_net_pts": round(p.sum(), ROUND) if n else 0.0,
        "match_avg_pts": round(p.mean(), ROUND) if n else float("nan"),
        "gross_pos_points": round(gross_pos, ROUND),
        "gross_neg_points": round(gross_neg, ROUND),
        "profit_factor": round(pf, ROUND),
        "nomatch_n": len(nomatch),
        "nomatch_bsl_rate_pct": round(nomatch_rate, ROUND),
        "ratio_match_over_nomatch": ratio,
        "unknown_n": len(unknown),
    }


def _combo_verdict(row, min_n, cohort_baseline):
    if row["match_n"] < min_n:
        return "thin"
    rate = row["match_bsl_rate_pct"]
    ratio = row["ratio_match_over_nomatch"]
    net = row["match_net_pts"]
    if pd.notna(ratio) and ratio >= 1.5 and rate >= cohort_baseline * 1.5 and net < 0:
        return "BLOCK_STUDY"
    if pd.notna(ratio) and ratio >= 1.5 and rate >= cohort_baseline * 1.5:
        return "RISK_SEP_NET_OK"
    if pd.notna(ratio) and ratio <= 0.67 and rate <= cohort_baseline * 0.67:
        return "PROTECTIVE"
    return "flat"


def run_combo_scan(cohort, cfg, cohort_baseline):
    """(E) Exhaustive combo scan inside prior-TP2 cohort.

    It groups exact bucket combinations, compares each group with its NO-MATCH
    complement within the same TP2-prior cohort, writes all rows to CSV, and
    prints only top-ranked BSL-risk separators.
    """
    combo = cfg.get("combo_scan", {})
    if not combo.get("enabled", False) or len(cohort) == 0:
        return

    work, available_dims, audit = build_combo_features(cohort, cfg)
    max_depth = min(int(combo.get("max_depth", len(available_dims))), len(available_dims))
    min_n = int(combo.get("min_match_n", MIN_SLICE_N))
    cohort_n = len(work)
    cohort_bsl_n = int((work[cfg["target_column"]] == cfg["target_value"]).sum())

    print("\n" + "=" * 80)
    print("(E) PRIOR-TP2 COMBO SCAN — BSL separation by entry gap/ATR/direction/slope")
    print(f"    cohort baseline: {cohort_bsl_n}/{cohort_n} = {cohort_baseline:.2f}%")
    print(f"    dimensions: {', '.join(available_dims)}")
    print(f"    field audit: gap_abs={audit['gap_abs_field']} | atr={audit['atr_field']} | "
          f"direction={audit['direction_field']} | slopes={audit['slope_fields']}")
    print("=" * 80)

    rows = []
    for depth in range(2, max_depth + 1):
        for dims in combinations(available_dims, depth):
            unknown_mask = work[list(dims)].isna().any(axis=1)
            for d in dims:
                unknown_mask = unknown_mask | work[d].astype("string").eq(UNKNOWN)
            unknown = work[unknown_mask]
            known = work[~unknown_mask]
            if len(known) == 0:
                continue

            grouped = known.groupby(list(dims), dropna=False, sort=False)
            for values, match_idx in grouped.groups.items():
                if not isinstance(values, tuple):
                    values = (values,)
                if any(str(v) == UNKNOWN for v in values):
                    continue
                match = known.loc[match_idx]
                if len(match) == 0:
                    continue
                # NO-MATCH is the rest of known TP2-prior cohort for this exact combo.
                nomatch = known.drop(index=match.index)
                row = {
                    "combo_depth": depth,
                    "dimensions": " + ".join(dims),
                    "condition": _combo_condition_text(dims, values),
                }
                for d, v in zip(dims, values):
                    row[d.replace("combo_", "")] = v
                row.update(_combo_group_metrics(
                    match, nomatch, unknown, cfg, cohort_baseline, cohort_bsl_n, cohort_n
                ))
                row["verdict"] = _combo_verdict(row, min_n, cohort_baseline)
                rows.append(row)

    if not rows:
        warn("Combo scan produced no rows. Check bucket fields and cohort size.")
        return

    out = pd.DataFrame(rows)
    verdict_rank = {
        "BLOCK_STUDY": 5,
        "RISK_SEP_NET_OK": 4,
        "PROTECTIVE": 3,
        "flat": 2,
        "thin": 1,
    }
    out["_verdict_rank"] = out["verdict"].map(verdict_rank).fillna(0)
    out["_net_neg_rank"] = out["match_net_pts"].apply(lambda x: 1 if x < 0 else 0)
    out = out.sort_values(
        ["_verdict_rank", "_net_neg_rank", "match_bsl_rate_pct", "match_bsl_count", "match_n"],
        ascending=[False, False, False, False, False],
    ).drop(columns=["_verdict_rank", "_net_neg_rank"]).reset_index(drop=True)

    out_path = Path(combo.get("out_file", "prior_tp2_bsl_combo_scan.csv"))
    out.to_csv(out_path, index=False)

    top_n = int(combo.get("top_n_print", 60))
    display_cols = [
        "verdict", "combo_depth", "condition", "match_n", "match_sessions",
        "match_positive_session_pct", "match_bsl_count", "match_bsl_rate_pct",
        "lift_vs_tp2_cohort", "bsl_coverage_of_tp2_bsl_pct", "match_net_pts",
        "match_avg_pts", "profit_factor", "nomatch_bsl_rate_pct",
        "ratio_match_over_nomatch", "unknown_n",
    ]
    display_cols = [c for c in display_cols if c in out.columns]
    print(out.head(top_n)[display_cols].to_string(index=False))
    print(f"\n    Wrote full combo scan: {out_path.resolve()}")
    print("    Read: BLOCK_STUDY = high BSL separation + negative net; "
          "RISK_SEP_NET_OK = high BSL but profitable/flat continuation; "
          "PROTECTIVE = lower BSL than TP2 cohort.")

    # Append a compact run-level ledger so repeated runs are auditable.
    ledger = Path(combo.get("ledger_file", "slice_ledger_combo.csv"))
    led = {
        "run_utc": datetime.now(timezone.utc).isoformat(),
        "input_file": cfg["input_file"],
        "target_def": f"{cfg['target_column']} == {cfg['target_value']}",
        "scope": "COMBO_SCAN_PRIOR_TP2",
        "cohort_n": cohort_n,
        "cohort_bsl_n": cohort_bsl_n,
        "cohort_bsl_rate_pct": round(cohort_baseline, ROUND),
        "dimensions": ",".join(available_dims),
        "gap_abs_field": audit["gap_abs_field"],
        "atr_field": audit["atr_field"],
        "direction_field": audit["direction_field"],
        "slope_fields": ",".join(audit["slope_fields"]),
        "rows_written": len(out),
        "block_study_rows": int((out["verdict"] == "BLOCK_STUDY").sum()),
        "risk_sep_net_ok_rows": int((out["verdict"] == "RISK_SEP_NET_OK").sum()),
        "protective_rows": int((out["verdict"] == "PROTECTIVE").sum()),
        "out_file": str(out_path.resolve()),
    }
    pd.DataFrame([led]).to_csv(ledger, mode="a", header=not ledger.exists(), index=False)
    print(f"    [LEDGER] appended combo summary -> {ledger.resolve()}")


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
    run_combo_scan(cohort, cfg, cohort_baseline)
    run_stack(cohort, cfg, cohort_baseline, root_label=cohort_label)

    print("\nDone. (Descriptive only - no rule was promoted.)")


if __name__ == "__main__":
    main()
