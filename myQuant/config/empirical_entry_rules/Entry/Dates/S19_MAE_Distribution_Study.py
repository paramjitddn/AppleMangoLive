#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S19_MAE_Distribution_Study.py
=============================

MAE distribution and recovery-profile study for Slice Explorer / MAE-MFE enriched positions.

Purpose
-------
Answers:
  - How far did trades go adverse (MAE distribution)?
  - Where did they finally end after each MAE band?
  - Which MAE bands still recover to TP2/winners?
  - Which MAE bands become CTS1-H / BSL / deep loss?
  - Does adverse movement happen before favorable movement?
  - How do key contexts (ATR, EMA, prior TP2, opening phase) change recoverability?

Input
-----
A positions CSV that already contains true path-derived MAE/MFE fields, usually:
    slice_explorer_positions_MAE_MFE.csv
or GUI-ready:
    GUI_INPUT_MAE/slice_explorer_positions.csv

Required columns:
    position_signed_points
    final_exit_norm
    position_mae_points
    position_mfe_points
    position_excursion_complete

Optional but strongly useful:
    position_mae_time_sec
    position_mfe_time_sec
    source_file
    position_id
    entry_atr_bucket
    entry_ema_gap_abs_bucket
    prior_tp2
    session_phase

Outputs
-------
    S19_MAE_Distribution.csv
    S19_MAE_FinalOutcome_Matrix.csv
    S19_MAE_ExitReason_Matrix.csv
    S19_MAE_TimeToAdverse.csv
    S19_MAE_Recovery_Profile.csv
    S19_MAE_Context_Profile.csv
    S19_MAE_Distribution_DECISION_COMPACT.csv
    S19_MAE_Distribution_TINY_SUMMARY.md
    S19_MAE_Distribution_Summary.json

Notes
-----
- Uses only rows with complete MAE/MFE by default.
- Does not make live-rule decisions. It produces descriptive evidence for later backtest.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.10g"

MAE_BINS = [-0.001, 1, 2, 3, 4, 5, 6, 7, 8, 10, 12, float("inf")]
MAE_LABELS = ["0-1", "1-2", "2-3", "3-4", "4-5", "5-6", "6-7", "7-8", "8-10", "10-12", ">=12"]

FINAL_BINS = [-float("inf"), -12, -7, -5, -3, 0, 2, 5, float("inf")]
FINAL_LABELS = ["<=-12", "-12_-7", "-7_-5", "-5_-3", "-3_0", "0_2", "2_5", ">5"]

TIME_BINS = [-0.001, 15, 30, 45, 60, 75, 90, 120, float("inf")]
TIME_LABELS = ["0-15s", "15-30s", "30-45s", "45-60s", "60-75s", "75-90s", "90-120s", ">120s"]

EXIT_ORDER = ["TP2", "TP1", "CTS1", "CTS1-H", "CTS1-S", "CTS2", "CTS2-H", "CTS2-S", "BSL", "TSL", "SESSION-END", "SESSION_END", "RATCHET", "UNKNOWN"]

CONTEXT_FIELDS_DEFAULT = [
    "entry_atr_bucket",
    "entry_ema_gap_abs_bucket",
    "entry_ema_gap_direction",
    "entry_ema_gap_slope_strength_bucket",
    "entry_atr_slope_points_strength_bucket",
    "entry_momentum_bucket",
    "entry_adverse_recent_velocity_bucket",
    "prior_tp2",
    "prior_exit_reason_1",
    "prior_exit_reason_2",
    "session_phase",
]

COMPACT_KEEP_COLUMNS = [
    "section", "cohort", "bucket", "trades", "share_pct", "sessions", "positive_session_pct",
    "net_points", "avg_points", "gross_positive_points", "gross_negative_points", "profit_factor", "win_rate_pct",
    "tp2_rate_pct", "cts1h_rate_pct", "bsl_rate_pct", "deep_loss_rate_pct", "recovery_rate_pct",
    "median_mae", "median_mfe", "median_final", "mae_before_mfe_rate_pct", "mfe_before_mae_rate_pct",
    "decision_note",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def _truthy(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.lower().isin({"true", "1", "1.0", "yes", "y", "t"})


def _norm_exit(x: Any) -> str:
    if x is None:
        return "UNKNOWN"
    s = str(x).strip().upper().replace("_", "-")
    if not s or s in {"NAN", "NONE", "NULL", "<NA>"}:
        return "UNKNOWN"
    if s == "SESSION-END":
        return "SESSION_END"
    return s


def _pct(num: float, den: float) -> float:
    if den is None or den == 0 or pd.isna(den):
        return np.nan
    return float(num) / float(den) * 100.0


def _profit_factor(points: pd.Series) -> float:
    pts = pd.to_numeric(points, errors="coerce").dropna()
    if pts.empty:
        return np.nan
    gp = float(pts[pts > 0].sum())
    gn = float(pts[pts < 0].sum())
    if gn == 0:
        return np.nan if gp == 0 else float("inf")
    return gp / abs(gn)


def _gross_pos(points: pd.Series) -> float:
    pts = pd.to_numeric(points, errors="coerce")
    return float(pts[pts > 0].sum(skipna=True))


def _gross_neg(points: pd.Series) -> float:
    pts = pd.to_numeric(points, errors="coerce")
    return float(pts[pts < 0].sum(skipna=True))


def _session_col(df: pd.DataFrame) -> Optional[str]:
    for c in ["source_file", "session_id", "date", "trade_date"]:
        if c in df.columns:
            return c
    return None


def _summary_for_group(g: pd.DataFrame, total_n: int, section: str, bucket: str, cohort: str = "ALL") -> Dict[str, Any]:
    pts = pd.to_numeric(g["position_signed_points"], errors="coerce")
    exits = g["final_exit_norm_norm"] if "final_exit_norm_norm" in g.columns else pd.Series("UNKNOWN", index=g.index)
    mae = pd.to_numeric(g.get("position_mae_points"), errors="coerce")
    mfe = pd.to_numeric(g.get("position_mfe_points"), errors="coerce")
    mae_t = pd.to_numeric(g.get("position_mae_time_sec"), errors="coerce") if "position_mae_time_sec" in g.columns else pd.Series(np.nan, index=g.index)
    mfe_t = pd.to_numeric(g.get("position_mfe_time_sec"), errors="coerce") if "position_mfe_time_sec" in g.columns else pd.Series(np.nan, index=g.index)

    n = int(len(g))
    wins = pts > 0
    tp2 = exits.eq("TP2")
    cts1h = exits.eq("CTS1-H")
    bsl = exits.eq("BSL")
    deep_loss = bsl | cts1h | (pts <= -7)
    sess_col = _session_col(g)
    if sess_col:
        sess_net = g.assign(_pts=pts).groupby(sess_col, dropna=False)["_pts"].sum(min_count=1)
        sessions = int(sess_net.shape[0])
        pos_sess_pct = _pct((sess_net > 0).sum(), sessions)
    else:
        sessions = np.nan
        pos_sess_pct = np.nan

    both_t = mae_t.notna() & mfe_t.notna()
    mae_before = both_t & (mae_t < mfe_t)
    mfe_before = both_t & (mfe_t < mae_t)

    pf = _profit_factor(pts)
    row = {
        "section": section,
        "cohort": cohort,
        "bucket": bucket,
        "trades": n,
        "share_pct": round(_pct(n, total_n), 2),
        "sessions": sessions,
        "positive_session_pct": round(pos_sess_pct, 2) if pd.notna(pos_sess_pct) else np.nan,
        "net_points": round(float(pts.sum(skipna=True)), 2),
        "avg_points": round(float(pts.mean()), 4) if n else np.nan,
        "median_final": round(float(pts.median()), 4) if n else np.nan,
        "gross_positive_points": round(_gross_pos(pts), 2),
        "gross_negative_points": round(_gross_neg(pts), 2),
        "profit_factor": round(float(pf), 4) if pd.notna(pf) and math.isfinite(float(pf)) else pf,
        "win_rate_pct": round(_pct(wins.sum(), n), 2),
        "tp2_rate_pct": round(_pct(tp2.sum(), n), 2),
        "cts1h_rate_pct": round(_pct(cts1h.sum(), n), 2),
        "bsl_rate_pct": round(_pct(bsl.sum(), n), 2),
        "deep_loss_rate_pct": round(_pct(deep_loss.sum(), n), 2),
        "recovery_rate_pct": round(_pct(wins.sum(), n), 2),
        "median_mae": round(float(mae.median()), 4) if n and mae.notna().any() else np.nan,
        "median_mfe": round(float(mfe.median()), 4) if n and mfe.notna().any() else np.nan,
        "mae_before_mfe_rate_pct": round(_pct(mae_before.sum(), both_t.sum()), 2) if both_t.any() else np.nan,
        "mfe_before_mae_rate_pct": round(_pct(mfe_before.sum(), both_t.sum()), 2) if both_t.any() else np.nan,
        "position_mae_time_median_sec": round(float(mae_t.median()), 2) if mae_t.notna().any() else np.nan,
        "position_mfe_time_median_sec": round(float(mfe_t.median()), 2) if mfe_t.notna().any() else np.nan,
    }
    row["decision_note"] = _decision_note(row)
    return row


def _decision_note(row: Dict[str, Any]) -> str:
    n = row.get("trades", 0) or 0
    avg = row.get("avg_points", np.nan)
    pf = row.get("profit_factor", np.nan)
    deep = row.get("deep_loss_rate_pct", np.nan)
    tp2 = row.get("tp2_rate_pct", np.nan)
    rec = row.get("recovery_rate_pct", np.nan)
    if n < 50:
        return "LOW_SAMPLE"
    if pd.notna(deep) and deep >= 25 and (pd.isna(pf) or pf < 0.8):
        return "FAILURE_DOMINANT"
    if pd.notna(tp2) and tp2 >= 25 and pd.notna(deep) and deep >= 15:
        return "AMPLIFIER_TP2_AND_TAIL"
    if pd.notna(rec) and rec >= 55 and pd.notna(avg) and avg > 0:
        return "RECOVERABLE_POSITIVE"
    if pd.notna(pf) and pf >= 1.05 and pd.notna(avg) and avg > 0:
        return "POSITIVE_SLICE"
    if pd.notna(deep) and deep <= 5 and (pd.isna(avg) or avg <= 0):
        return "LOW_TAIL_BUT_LOW_EDGE"
    return "MIXED"


def _make_buckets(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["position_mae_points"] = pd.to_numeric(out["position_mae_points"], errors="coerce")
    out["position_mfe_points"] = pd.to_numeric(out["position_mfe_points"], errors="coerce")
    out["position_signed_points"] = pd.to_numeric(out["position_signed_points"], errors="coerce")
    out["mae_bucket"] = pd.cut(out["position_mae_points"], bins=MAE_BINS, labels=MAE_LABELS, include_lowest=True, right=True)
    out["final_points_bucket"] = pd.cut(out["position_signed_points"], bins=FINAL_BINS, labels=FINAL_LABELS, include_lowest=True, right=True)
    if "position_mae_time_sec" in out.columns:
        out["mae_time_bucket"] = pd.cut(pd.to_numeric(out["position_mae_time_sec"], errors="coerce"), bins=TIME_BINS, labels=TIME_LABELS, include_lowest=True, right=True)
    else:
        out["mae_time_bucket"] = "UNKNOWN"
    out["final_exit_norm_norm"] = out.get("final_exit_norm", pd.Series("UNKNOWN", index=out.index)).map(_norm_exit)
    return out


def _complete_filter(df: pd.DataFrame, require_complete: bool = True) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    meta: Dict[str, Any] = {"rows_total": int(len(df))}
    required = ["position_signed_points", "position_mae_points", "position_mfe_points", "final_exit_norm"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise SystemExit(f"[HARD STOP] positions CSV missing required column(s): {', '.join(missing)}")
    mask = pd.Series(True, index=df.index)
    if require_complete:
        if "position_excursion_complete" not in df.columns:
            raise SystemExit("[HARD STOP] position_excursion_complete missing. Run PositionExcursionEnricher first.")
        mask &= _truthy(df["position_excursion_complete"])
    for c in ["position_signed_points", "position_mae_points", "position_mfe_points"]:
        mask &= pd.to_numeric(df[c], errors="coerce").notna()
    out = df[mask].copy()
    meta["rows_complete_used"] = int(len(out))
    meta["rows_excluded"] = int(len(df) - len(out))
    meta["complete_coverage_pct"] = round(_pct(len(out), len(df)), 2)
    return out, meta


def build_mae_distribution(df: pd.DataFrame) -> pd.DataFrame:
    total_n = len(df)
    rows = []
    for label in MAE_LABELS:
        g = df[df["mae_bucket"].astype(str).eq(str(label))]
        if len(g):
            rows.append(_summary_for_group(g, total_n, "mae_bucket", str(label)))
    return pd.DataFrame(rows)


def build_matrix(df: pd.DataFrame, col: str, normalize: bool = False) -> pd.DataFrame:
    piv = pd.pivot_table(df, index="mae_bucket", columns=col, values="position_signed_points", aggfunc="count", fill_value=0, observed=False)
    # Stable row/column order where possible.
    piv = piv.reindex(MAE_LABELS).fillna(0).astype(int)
    if normalize:
        den = piv.sum(axis=1).replace(0, np.nan)
        piv = piv.div(den, axis=0) * 100.0
        return piv.round(2).reset_index()
    return piv.reset_index()


def build_time_to_adverse(df: pd.DataFrame) -> pd.DataFrame:
    total_n = len(df)
    rows = []
    if "mae_time_bucket" not in df.columns:
        return pd.DataFrame()
    for label in TIME_LABELS:
        g = df[df["mae_time_bucket"].astype(str).eq(str(label))]
        if len(g):
            rows.append(_summary_for_group(g, total_n, "mae_time_bucket", str(label)))
    return pd.DataFrame(rows)


def build_recovery_profile(df: pd.DataFrame) -> pd.DataFrame:
    total_n = len(df)
    rows = []
    # MAE bucket x ordering of extrema.
    mae_t = pd.to_numeric(df.get("position_mae_time_sec"), errors="coerce") if "position_mae_time_sec" in df.columns else pd.Series(np.nan, index=df.index)
    mfe_t = pd.to_numeric(df.get("position_mfe_time_sec"), errors="coerce") if "position_mfe_time_sec" in df.columns else pd.Series(np.nan, index=df.index)
    tmp = df.copy()
    tmp["path_order"] = np.where(mae_t < mfe_t, "MAE_BEFORE_MFE", np.where(mfe_t < mae_t, "MFE_BEFORE_MAE", "TIE_OR_UNKNOWN"))
    for mae_label in MAE_LABELS:
        sub = tmp[tmp["mae_bucket"].astype(str).eq(str(mae_label))]
        for order in ["MAE_BEFORE_MFE", "MFE_BEFORE_MAE", "TIE_OR_UNKNOWN"]:
            g = sub[sub["path_order"].eq(order)]
            if len(g):
                rows.append(_summary_for_group(g, total_n, "mae_bucket_x_path_order", f"{mae_label}|{order}", cohort=order))
    return pd.DataFrame(rows)


def build_context_profile(df: pd.DataFrame, context_fields: Sequence[str], min_n: int) -> pd.DataFrame:
    total_n = len(df)
    rows = []
    for field in context_fields:
        if field not in df.columns:
            continue
        ser = df[field].astype(str).fillna("UNKNOWN")
        for val, idx in ser.groupby(ser).groups.items():
            if str(val).lower() in {"nan", "none", "<na>", ""}:
                continue
            g = df.loc[idx]
            if len(g) < min_n:
                continue
            rows.append(_summary_for_group(g, total_n, f"context:{field}", str(val), cohort=f"{field}={val}"))
    return pd.DataFrame(rows)


def build_compact_decision(dist: pd.DataFrame, time_df: pd.DataFrame, recovery: pd.DataFrame, context: pd.DataFrame, top_n: int) -> pd.DataFrame:
    frames = []
    if not dist.empty:
        frames.append(dist.copy())
    if not time_df.empty:
        frames.append(time_df.copy())

    if not context.empty:
        # Keep strongest risk, strongest positive/recoverable, and low-tail slices.
        c = context.copy()
        c["_risk_score"] = pd.to_numeric(c.get("deep_loss_rate_pct"), errors="coerce").fillna(0) * np.log1p(pd.to_numeric(c.get("trades"), errors="coerce").fillna(0))
        c["_pos_score"] = (pd.to_numeric(c.get("avg_points"), errors="coerce").fillna(0) * np.log1p(pd.to_numeric(c.get("trades"), errors="coerce").fillna(0)))
        risk = c.sort_values(["_risk_score", "trades"], ascending=[False, False]).head(top_n)
        pos = c.sort_values(["_pos_score", "trades"], ascending=[False, False]).head(top_n)
        lowtail = c[c.get("deep_loss_rate_pct", pd.Series(np.nan, index=c.index)).notna()].sort_values(["deep_loss_rate_pct", "trades"], ascending=[True, False]).head(top_n)
        frames.extend([risk, pos, lowtail])

    if not recovery.empty:
        r = recovery.copy()
        # Keep meaningful path-order rows only.
        r = r[pd.to_numeric(r.get("trades"), errors="coerce").fillna(0) >= 50]
        frames.append(r.head(top_n * 3))

    if not frames:
        return pd.DataFrame(columns=COMPACT_KEEP_COLUMNS)
    out = pd.concat(frames, ignore_index=True)
    # Deduplicate exact section/cohort/bucket rows.
    out = out.drop_duplicates(["section", "cohort", "bucket"], keep="first")
    for c in COMPACT_KEEP_COLUMNS:
        if c not in out.columns:
            out[c] = np.nan
    return out[COMPACT_KEEP_COLUMNS]


def _top_row(df: pd.DataFrame, sort_col: str, ascending: bool = False, min_n: int = 50) -> Optional[Dict[str, Any]]:
    if df.empty or sort_col not in df.columns:
        return None
    sub = df[pd.to_numeric(df.get("trades"), errors="coerce").fillna(0) >= min_n].copy()
    if sub.empty:
        return None
    sub[sort_col] = pd.to_numeric(sub[sort_col], errors="coerce")
    sub = sub.dropna(subset=[sort_col])
    if sub.empty:
        return None
    return sub.sort_values(sort_col, ascending=ascending).iloc[0].to_dict()


def write_tiny_summary(path: Path, meta: Dict[str, Any], dist: pd.DataFrame, context: pd.DataFrame, time_df: pd.DataFrame) -> None:
    high_mae = dist[dist["bucket"].isin(["7-8", "8-10", "10-12", ">=12"])] if not dist.empty else pd.DataFrame()
    worst_mae = _top_row(dist, "deep_loss_rate_pct", ascending=False) if not dist.empty else None
    best_recovery = _top_row(dist, "recovery_rate_pct", ascending=False) if not dist.empty else None
    risk_ctx = _top_row(context, "deep_loss_rate_pct", ascending=False) if not context.empty else None
    pos_ctx = _top_row(context, "avg_points", ascending=False) if not context.empty else None
    early_time = time_df[time_df["bucket"].isin(["0-15s", "15-30s", "30-45s", "45-60s", "60-75s"])] if not time_df.empty else pd.DataFrame()

    lines = []
    lines.append("# S19 MAE Distribution — tiny summary")
    lines.append("")
    lines.append(f"Rows used: {meta.get('rows_complete_used')} / {meta.get('rows_total')} complete ({meta.get('complete_coverage_pct')}%).")
    lines.append("")
    if not dist.empty:
        lines.append("## MAE bands")
        for _, r in dist.iterrows():
            lines.append(
                f"- {r['bucket']}: n={int(r['trades'])}, avg={r['avg_points']}, PF={r['profit_factor']}, "
                f"win={r['win_rate_pct']}%, TP2={r['tp2_rate_pct']}%, CTS1-H={r['cts1h_rate_pct']}%, "
                f"BSL={r['bsl_rate_pct']}%, deep={r['deep_loss_rate_pct']}%."
            )
        lines.append("")
    if worst_mae:
        lines.append(f"Worst deep-loss MAE band: {worst_mae.get('bucket')} with deep_loss={worst_mae.get('deep_loss_rate_pct')}%, avg={worst_mae.get('avg_points')}, PF={worst_mae.get('profit_factor')}.")
    if best_recovery:
        lines.append(f"Most recoverable MAE band: {best_recovery.get('bucket')} with recovery={best_recovery.get('recovery_rate_pct')}%, TP2={best_recovery.get('tp2_rate_pct')}%.")
    if not high_mae.empty:
        hn = int(high_mae["trades"].sum())
        hdeep = np.average(pd.to_numeric(high_mae["deep_loss_rate_pct"], errors="coerce"), weights=pd.to_numeric(high_mae["trades"], errors="coerce")) if hn else np.nan
        lines.append(f"MAE >=7 population: n={hn}, weighted deep-loss rate≈{round(float(hdeep),2) if pd.notna(hdeep) else 'n/a'}%.")
    if risk_ctx:
        lines.append(f"Top context risk by deep-loss rate: {risk_ctx.get('cohort')} / {risk_ctx.get('bucket')} n={risk_ctx.get('trades')}, deep={risk_ctx.get('deep_loss_rate_pct')}%, avg={risk_ctx.get('avg_points')}, PF={risk_ctx.get('profit_factor')}.")
    if pos_ctx:
        lines.append(f"Top context by avg points: {pos_ctx.get('cohort')} / {pos_ctx.get('bucket')} n={pos_ctx.get('trades')}, avg={pos_ctx.get('avg_points')}, PF={pos_ctx.get('profit_factor')}, deep={pos_ctx.get('deep_loss_rate_pct')}%.")
    if not early_time.empty:
        early_n = int(early_time["trades"].sum())
        lines.append(f"Early MAE <=75s rows across time buckets: n={early_n}. Use time buckets to separate early failure from late giveback.")
    lines.append("")
    lines.append("Decision use: find the MAE level where TP2/recovery collapses and BSL/CTS1-H/deep-loss rises. Use that break for early-failure exits; use MFE/giveback studies separately for dynamic trailing.")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="S19 MAE distribution and recovery-profile study.")
    ap.add_argument("--positions", required=True, help="MAE/MFE-enriched positions CSV")
    ap.add_argument("--out-dir", default=None, help="Output folder. Default: positions CSV folder")
    ap.add_argument("--prefix", default="S19_MAE_Distribution", help="Output filename prefix")
    ap.add_argument("--include-incomplete", action="store_true", help="Do not require position_excursion_complete=True")
    ap.add_argument("--min-context-n", type=int, default=50, help="Minimum rows for context slices. Default: 50")
    ap.add_argument("--top-n", type=int, default=20, help="Rows retained per compact leaderboard. Default: 20")
    ap.add_argument("--context-fields", default="", help="Comma-separated context fields. Default: built-in pre-entry/prior/session fields")
    args = ap.parse_args(argv)

    pos_path = Path(args.positions).expanduser().resolve()
    if not pos_path.is_file():
        raise SystemExit(f"[HARD STOP] positions CSV not found: {pos_path}")
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else pos_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    log(f"Positions CSV : {pos_path}")
    log(f"Output folder : {out_dir}")
    log(f"Prefix        : {args.prefix}")

    raw = pd.read_csv(pos_path, low_memory=False)
    df, meta = _complete_filter(raw, require_complete=not args.include_incomplete)
    df = _make_buckets(df)

    log(f"Rows used     : {meta['rows_complete_used']} / {meta['rows_total']} ({meta['complete_coverage_pct']}%)")

    context_fields = [x.strip() for x in args.context_fields.split(",") if x.strip()] if args.context_fields.strip() else CONTEXT_FIELDS_DEFAULT

    dist = build_mae_distribution(df)
    final_matrix = build_matrix(df, "final_points_bucket", normalize=False)
    final_matrix_pct = build_matrix(df, "final_points_bucket", normalize=True)
    exit_matrix = build_matrix(df, "final_exit_norm_norm", normalize=False)
    exit_matrix_pct = build_matrix(df, "final_exit_norm_norm", normalize=True)
    time_df = build_time_to_adverse(df)
    recovery = build_recovery_profile(df)
    context = build_context_profile(df, context_fields, min_n=args.min_context_n)
    compact = build_compact_decision(dist, time_df, recovery, context, top_n=args.top_n)

    # Add percent matrices as sibling outputs too; primary named matrices remain counts.
    paths = {
        "distribution": out_dir / f"{args.prefix}.csv",
        "final_matrix": out_dir / f"{args.prefix}_FinalOutcome_Matrix.csv",
        "final_matrix_pct": out_dir / f"{args.prefix}_FinalOutcome_Matrix_PCT.csv",
        "exit_matrix": out_dir / f"{args.prefix}_ExitReason_Matrix.csv",
        "exit_matrix_pct": out_dir / f"{args.prefix}_ExitReason_Matrix_PCT.csv",
        "time": out_dir / f"{args.prefix}_TimeToAdverse.csv",
        "recovery": out_dir / f"{args.prefix}_Recovery_Profile.csv",
        "context": out_dir / f"{args.prefix}_Context_Profile.csv",
        "compact": out_dir / f"{args.prefix}_DECISION_COMPACT.csv",
        "summary_md": out_dir / f"{args.prefix}_TINY_SUMMARY.md",
        "summary_json": out_dir / f"{args.prefix}_Summary.json",
    }

    dist.to_csv(paths["distribution"], index=False, float_format=CSV_FLOAT_FORMAT)
    final_matrix.to_csv(paths["final_matrix"], index=False, float_format=CSV_FLOAT_FORMAT)
    final_matrix_pct.to_csv(paths["final_matrix_pct"], index=False, float_format=CSV_FLOAT_FORMAT)
    exit_matrix.to_csv(paths["exit_matrix"], index=False, float_format=CSV_FLOAT_FORMAT)
    exit_matrix_pct.to_csv(paths["exit_matrix_pct"], index=False, float_format=CSV_FLOAT_FORMAT)
    time_df.to_csv(paths["time"], index=False, float_format=CSV_FLOAT_FORMAT)
    recovery.to_csv(paths["recovery"], index=False, float_format=CSV_FLOAT_FORMAT)
    context.to_csv(paths["context"], index=False, float_format=CSV_FLOAT_FORMAT)
    compact.to_csv(paths["compact"], index=False, float_format=CSV_FLOAT_FORMAT)
    write_tiny_summary(paths["summary_md"], meta, dist, context, time_df)

    summary = {
        **meta,
        "outputs": {k: str(v) for k, v in paths.items()},
        "mae_buckets": MAE_LABELS,
        "final_buckets": FINAL_LABELS,
        "time_buckets": TIME_LABELS,
        "context_fields_used": [c for c in context_fields if c in df.columns],
        "distribution_rows": int(len(dist)),
        "context_rows": int(len(context)),
        "compact_rows": int(len(compact)),
    }
    paths["summary_json"].write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    log("\nSaved:")
    for k in ["distribution", "final_matrix", "exit_matrix", "time", "recovery", "context", "compact", "summary_md", "summary_json"]:
        log(f"  {paths[k]}")
    log("\nSummary:")
    log(f"  Complete rows used   : {meta['rows_complete_used']} / {meta['rows_total']} ({meta['complete_coverage_pct']}%)")
    log(f"  MAE distribution rows: {len(dist)}")
    log(f"  Context rows         : {len(context)}")
    log(f"  Compact rows         : {len(compact)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
