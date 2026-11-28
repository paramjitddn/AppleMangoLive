#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S23_WithinBlock_SeparationScanner.py
====================================

Finer-comb companion to S22. S22 tells you WHERE collapse sits across the book.
S23 takes ONE block (a metric==value conditioning clause, stackable with AND) and,
holding that block fixed, asks the real research question:

    Inside this block, what market structure separates the COLLAPSE trades
    from the non-collapse (profitable) trades?

It does NOT evaluate removing the block. The block is the arena. For every OTHER
metric it contrasts two sub-populations within the block:

    A = COLLAPSE within block          (the losers,  e.g. 322 / -2348 pts)
    B = NOT COLLAPSE within block       (the rest,    e.g. 1061 / +2220 pts)

Per contrast metric x bucket it reports:
    aN,bN              counts of A / B in the secondary bucket
    aShare,bShare      bucket's share WITHIN A / WITHIN B
    share_gap          aShare - bShare   (+ = collapse-leaning secondary state)
    sub_n              aN + bN
    sub_collapse_rate  aN / sub_n  (within-block collapse rate for this 2nd state)
    within_block_lift  sub_collapse_rate / block_collapse_rate
    sub_net_pts        net points of ALL sub_n trades  (is this pocket net-negative?)
    a_net_pts,b_net_pts collapse vs non-collapse net inside the sub-bucket

Per contrast metric it reports a separation score:
    tvd                0.5 * sum|aShare-bShare|  (total-variation distance A vs B)
    worst_*            the adequately-sized secondary bucket with the most
                       negative sub_net (the carve candidate) and its complement net.

Zero-sum within the block is enforced and audited. Two-decimal uniformity on
derived metrics. Reuses S21 labels and points exactly like S22 (no new inputs).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

CSV_FLOAT_FORMAT = "%.17g"
UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}
DEFAULT_PREFIX = "S23_WithinBlock_SeparationScanner"

DEFAULT_METRICS = [
    "entry_ema_gap_signed_bucket", "entry_ema_gap_signed_micro_bucket",
    "entry_ema_gap_abs_bucket", "entry_ema_gap_abs_micro_bucket",
    "entry_ema_gap_direction", "entry_ema_gap_signed_per_atr_bucket",
    "entry_ema_gap_abs_per_atr_bucket", "entry_ema_gap_signed_per_atr_sign",
    "entry_ema_gap_slope_strength_bucket", "entry_ema_fast_slope_points_strength_bucket",
    "entry_atr_bucket", "entry_atr_slope_points_strength_bucket",
    "entry_atr_delta_last3_bucket", "entry_atr_trail50_bucket",
    "entry_atr_extension_state", "entry_ema_gap_trail50_bucket",
    "entry_ema_gap_extension_state", "entry_ema_gap_abs_trail50_bucket",
    "entry_ema_gap_abs_extension_state", "entry_momentum_bucket",
    "entry_momentum_slope_strength_bucket", "entry_momentum_delta_last3_strength_bucket",
    "entry_momentum_accel_last3_bucket", "entry_momentum_accel_last3_sign",
    "entry_momentum_quality_trail50_bucket", "entry_momentum_quality_extension_state",
    "entry_adverse_recent_velocity_bucket", "entry_adverse_recent_velocity_sign",
    "entry_adverse_points_recent_high_bucket", "entry_adverse_points_session_high_bucket",
    "entry_dist_to_session_high_atr_bucket", "preentry_favorable_velocity_0_5_ptps_bucket",
    "preentry_favorable_velocity_0_10_ptps_bucket", "preentry_favorable_velocity_0_15_ptps_bucket",
    "preentry_max_favorable_velocity_5s_ptps_bucket", "preentry_max_favorable_velocity_10s_ptps_bucket",
    "preentry_favorable_accel_5s_to_10s_bucket",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def load_s21_module(path: Path):
    if not path.exists():
        raise FileNotFoundError(f"S21 script not found: {path}")
    spec = importlib.util.spec_from_file_location("s21_diag", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import S21 script: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["s21_diag"] = mod
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def pct(num: float, den: float) -> float:
    try:
        den = float(den)
    except Exception:
        return np.nan
    if not den:
        return np.nan
    return 100.0 * float(num) / den


def round2(x: Any) -> float:
    try:
        if pd.isna(x):
            return np.nan
    except Exception:
        pass
    try:
        return round(float(x), 2)
    except Exception:
        return np.nan


def norm_text(x: Any) -> str:
    if x is None:
        return "UNKNOWN"
    try:
        if pd.isna(x):
            return "UNKNOWN"
    except Exception:
        pass
    s = str(x).strip()
    if not s or s.upper() in UNKNOWN_TOKENS:
        return "UNKNOWN"
    return s


def valid_value(x: Any) -> bool:
    return norm_text(x).upper() not in UNKNOWN_TOKENS


def norm_series(s: pd.Series) -> pd.Series:
    return s.map(norm_text).astype("object")


def metric_values_zero_sum(df: pd.DataFrame, field: str) -> pd.Series:
    if field not in df.columns:
        return pd.Series(["UNKNOWN"] * len(df), index=df.index, dtype="object")
    s = norm_series(df[field])
    return s.where(s.map(valid_value), "UNKNOWN")


def default_label_args(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(
        hard_collapse_mae=args.hard_collapse_mae,
        deep_collapse_mae=args.deep_collapse_mae,
        grind_mae_min=args.grind_mae_min,
        recover_mfe_min=args.recover_mfe_min,
        points_col=args.points_col,
    )


def parse_block_clauses(items: List[str]) -> List[Tuple[str, str]]:
    """Each clause is 'metric=value'. Returns normalized (metric, value) pairs."""
    clauses: List[Tuple[str, str]] = []
    for raw in items:
        if "=" not in str(raw):
            raise ValueError(f"--block must be metric=value, got: {raw}")
        metric, value = str(raw).split("=", 1)
        clauses.append((metric.strip(), norm_text(value.strip())))
    if not clauses:
        raise ValueError("At least one --block metric=value clause is required.")
    return clauses


def block_mask(df: pd.DataFrame, clauses: List[Tuple[str, str]]) -> pd.Series:
    mask = pd.Series(True, index=df.index)
    for metric, value in clauses:
        if metric not in df.columns:
            raise KeyError(f"Block metric not in dataset: {metric}")
        vals = metric_values_zero_sum(df, metric)
        mask &= vals.eq(value)
    return mask


def net_pts(sub: pd.DataFrame) -> float:
    p = pd.to_numeric(sub["_pts"], errors="coerce").dropna()
    return float(p.sum()) if len(p) else np.nan


def contrast_metric(block: pd.DataFrame, a_mask: pd.Series, field: str,
                    a_n: int, b_n: int, block_rate: float, min_sub_n: int) -> Tuple[List[Dict], Dict]:
    """Contrast A (collapse) vs B (rest) within the block over one secondary metric."""
    vals = metric_values_zero_sum(block, field)
    rows: List[Dict[str, Any]] = []
    tvd = 0.0
    worst = {"bucket": "", "sub_net": np.nan, "wlift": np.nan, "complement_net": np.nan}
    total_net_all = net_pts(block)
    for value in sorted(vals.unique()):
        sel = vals.eq(value)
        sub = block[sel]
        sub_a = block[sel & a_mask]
        sub_b = block[sel & ~a_mask]
        an, bn = int(len(sub_a)), int(len(sub_b))
        sn = an + bn
        a_share = pct(an, a_n)
        b_share = pct(bn, b_n)
        gap = (a_share - b_share) if (pd.notna(a_share) and pd.notna(b_share)) else np.nan
        if pd.notna(gap):
            tvd += abs(gap) / 200.0  # 0.5 * sum|share|, shares in percent -> /200
        sub_net = net_pts(sub)
        sub_rate = pct(an, sn)
        wlift = (sub_rate / block_rate) if (block_rate and pd.notna(sub_rate)) else np.nan
        # carve candidate: adequately sized, net-negative pocket, complement still net-positive
        if sn >= min_sub_n and pd.notna(sub_net) and sub_net < 0:
            comp_net = (total_net_all - sub_net) if pd.notna(total_net_all) else np.nan
            if not (pd.notna(worst["sub_net"])) or sub_net < worst["sub_net"]:
                worst = {"bucket": value, "sub_net": sub_net, "wlift": wlift, "complement_net": comp_net}
        rows.append({
            "rt": "DIST", "contrast_metric": field, "bucket": str(value),
            "aN": an, "bN": bn, "sub_n": sn,
            "aShare_pct": round2(a_share), "bShare_pct": round2(b_share),
            "share_gap_pct": round2(gap),
            "sub_collapse_rate_pct": round2(sub_rate),
            "within_block_lift": round2(wlift),
            "sub_net_pts": round2(sub_net),
            "a_net_pts": round2(net_pts(sub_a)),
            "b_net_pts": round2(net_pts(sub_b)),
        })
    coverage = pct(int(vals.map(valid_value).sum()), len(block))
    summary = {
        "rt": "METRIC", "contrast_metric": field,
        "tvd": round2(tvd), "coverage_pct": round2(coverage),
        "worst_bucket": worst["bucket"],
        "worst_sub_net_pts": round2(worst["sub_net"]),
        "worst_within_block_lift": round2(worst["wlift"]),
        "worst_complement_net_pts": round2(worst["complement_net"]),
        "zero_sum_ok": bool(sum(r["sub_n"] for r in rows) == len(block)),
    }
    return rows, summary


def run(args: argparse.Namespace) -> int:
    positions_path = Path(args.positions).expanduser().resolve()
    if not positions_path.exists():
        raise FileNotFoundError(positions_path)

    s21_path = Path(args.s21_script)
    if not s21_path.is_absolute():
        for c in [Path.cwd() / s21_path, positions_path.parent / s21_path, Path(__file__).resolve().parent / s21_path]:
            if c.exists():
                s21_path = c.resolve()
                break
    s21 = load_s21_module(s21_path)

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    df = pd.read_csv(positions_path, low_memory=False)
    df = s21.derive_research_buckets(df)
    exit_reason, exit_col = s21.get_exit_series(df)
    points, points_col = s21.get_points_series(df, args.points_col)
    label, detail, label_meta = s21.build_labels(df, default_label_args(args), exit_reason, points)
    df["_label"] = label.astype(str)
    df["_pts"] = pd.to_numeric(points, errors="coerce")

    clauses = parse_block_clauses(args.block)
    mask = block_mask(df, clauses)
    block = df[mask].copy()
    block_n = int(len(block))
    if block_n == 0:
        raise SystemExit(f"!! Block is EMPTY for clauses {clauses}. Nothing to contrast.")

    counter_label = args.counter_label.strip().upper()
    a_mask = block["_label"].eq("COLLAPSE")
    if counter_label and counter_label != "NOT_COLLAPSE":
        keep = a_mask | block["_label"].eq(counter_label)
        block = block[keep].copy()
        a_mask = block["_label"].eq("COLLAPSE")
        block_n = int(len(block))
    a_n = int(a_mask.sum())
    b_n = block_n - a_n
    block_rate = pct(a_n, block_n)

    if a_n == 0 or b_n == 0:
        raise SystemExit(f"!! Block has one-sided population (A={a_n}, B={b_n}); no contrast possible.")

    block_metrics = {m for m, _ in clauses}
    contrast_metrics = [m.strip() for item in args.contrast_metrics for m in str(item).split(",") if m.strip()] \
        if args.contrast_metrics else list(DEFAULT_METRICS)
    contrast_metrics = [m for m in dict.fromkeys(contrast_metrics) if m not in block_metrics]

    log(f"Block clauses: {clauses}")
    log(f"Block n={block_n} | A(COLLAPSE)={a_n} ({round2(block_rate)}%, {round2(net_pts(block[a_mask]))} pts) "
        f"| B({counter_label})={b_n} ({round2(net_pts(block[~a_mask]))} pts)")

    dist_rows: List[Dict[str, Any]] = []
    metric_rows: List[Dict[str, Any]] = []
    for field in contrast_metrics:
        drows, summ = contrast_metric(block, a_mask, field, a_n, b_n, block_rate, args.min_sub_n)
        dist_rows.extend(drows)
        metric_rows.append(summ)

    metric_rows.sort(key=lambda r: (-(r["tvd"] if pd.notna(r["tvd"]) else -1)))
    rank = {r["contrast_metric"]: i + 1 for i, r in enumerate(metric_rows)}
    for r in dist_rows:
        r["metric_rank"] = rank.get(r["contrast_metric"])
    for r in metric_rows:
        r["metric_rank"] = rank.get(r["contrast_metric"])

    b_label_mix = block[~a_mask]["_label"].value_counts().to_dict()
    meta = {
        "positions_file": str(positions_path), "positions_sha256": sha256_file(positions_path),
        "block_clauses": [f"{m}={v}" for m, v in clauses], "counter_label": counter_label,
        "block_n": block_n, "A_collapse_n": a_n, "A_collapse_net_pts": round2(net_pts(block[a_mask])),
        "B_counter_n": b_n, "B_counter_net_pts": round2(net_pts(block[~a_mask])),
        "block_collapse_rate_pct": round2(block_rate), "B_label_mix": b_label_mix,
        "contrast_metric_count": len(contrast_metrics), "min_sub_n": args.min_sub_n,
        "points_column": points_col, "exit_reason_column": exit_col,
    }

    out = pd.DataFrame(dist_rows)
    msum = pd.DataFrame(metric_rows)
    prefix = args.prefix or DEFAULT_PREFIX
    out_path = out_dir / f"{prefix}.csv"
    rank_path = out_dir / f"{prefix}_METRIC_RANK.csv"
    meta_path = out_dir / f"{prefix}_META.json"
    out.to_csv(out_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    msum.to_csv(rank_path, index=False, quoting=csv.QUOTE_MINIMAL, float_format=CSV_FLOAT_FORMAT)
    meta_path.write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")

    zfail = int((~msum["zero_sum_ok"]).sum()) if not msum.empty else 0
    if zfail:
        log(f"!! WITHIN-BLOCK ZERO-SUM FAILURES: {zfail}")
    log("Top within-block separators (by TVD):")
    for r in metric_rows[:8]:
        log(f"  {r['metric_rank']:>2}. {r['contrast_metric']:<46} tvd={r['tvd']:<5} "
            f"worst={r['worst_bucket']} sub_net={r['worst_sub_net_pts']} wlift={r['worst_within_block_lift']}")
    log(f"Output: {out_path}")
    log(f"Rank  : {rank_path}")
    log(f"Meta  : {meta_path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="S23 within-block separation scanner (collapse vs rest)")
    ap.add_argument("--positions", required=True)
    ap.add_argument("--block", action="append", default=["entry_atr_bucket=ATR_HIGH_0.50_0.80"],
                    help="Conditioning clause metric=value. Repeatable (AND). Default: the ATR_HIGH example.")
    ap.add_argument("--contrast-metrics", action="append", default=[],
                    help="Comma-separated metrics to contrast. Default: full list minus block metrics.")
    ap.add_argument("--counter-label", default="NOT_COLLAPSE",
                    help="B population: NOT_COLLAPSE (default) or a specific label e.g. RECOVER.")
    ap.add_argument("--min-sub-n", type=int, default=25, help="Min sub-bucket size to flag as a carve candidate.")
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--prefix", default=DEFAULT_PREFIX)
    ap.add_argument("--points-col", default="")
    ap.add_argument("--s21-script", default="S21_CollapseRecover_EntryResearchScanner_BROAD_FIRST_DIAGNOSTIC.py")
    ap.add_argument("--hard-collapse-mae", type=float, default=12.0)
    ap.add_argument("--deep-collapse-mae", type=float, default=7.0)
    ap.add_argument("--grind-mae-min", type=float, default=3.0)
    ap.add_argument("--recover-mfe-min", type=float, default=2.0)
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
