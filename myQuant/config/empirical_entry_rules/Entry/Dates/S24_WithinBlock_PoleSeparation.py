#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S24_WithinBlock_PoleSeparation.py
=================================

Why this exists
---------------
S23 contrasted COLLAPSE vs NOT-COLLAPSE on *bucketed* features, one feature at a
time (TVD). That instrument is blind to three things, so a low TVD does NOT mean
"no structure":
  1) wrong target - the collapse LABEL is exit/path-defined; the real signal is in
     the P&L poles (deep losers vs strong winners), with the shallow middle dropped.
  2) marginal blindness - TVD is one feature at a time; separating structure usually
     lives in feature COMBINATIONS (XOR-like), invisible to any single-feature stat.
  3) bucket granularity - winners at 0.52 and losers at 0.58 share one ATR bucket;
     raw CONTINUOUS values may split where bins cannot.

S24 attacks all three inside a conditioning block (default ATR_HIGH_0.50_0.80):
  A) Raw-continuous separation ranking  - per numeric field: mean gap, Cohen's d,
     KS distance, single-feature AUC (Mann-Whitney). Ranked by |AUC-0.5|.
  B) Shallow interaction tree           - depth<=3 tree on raw fields -> human-readable
     rules; leaf purity shows which COMBINATIONS isolate losers. Importances vs the
     univariate AUC expose interaction-only features (weak alone, strong in combo).
  C) Session concentration check        - is the loser pole clustered in a few
     sessions (HHI) vs the winner pole? Verifies the edge is market-defined, not
     time/prior-clustered (per the research mandate).

Poles (default): LOSER = block COLLAPSE with realized pts <= -deep (deep-loss tail);
WINNER = block NOT-COLLAPSE, top-N by realized pts, N balanced to loser count. The
shallow middle is dropped on purpose. Reuses S21 labels/points exactly (no new input,
no points guessing). Two-decimal uniformity on reported metrics.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

UNKNOWN_TOKENS = {"", "UNKNOWN", "NAN", "NONE", "<NA>", "NA", "NULL"}
DEFAULT_PREFIX = "S24_WithinBlock_PoleSeparation"
# columns that are never candidate features
EXCLUDE_COLS = {"_label", "_pts", "_detail"}
EXCLUDE_SUBSTR = ("bucket", "state", "_sign", "direction", "id", "index", "time", "date", "file")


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


def round4(x: Any) -> float:
    try:
        return round(float(x), 4) if pd.notna(x) else np.nan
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
    return "UNKNOWN" if (not s or s.upper() in UNKNOWN_TOKENS) else s


def metric_values_zero_sum(df: pd.DataFrame, field: str) -> pd.Series:
    if field not in df.columns:
        return pd.Series(["UNKNOWN"] * len(df), index=df.index, dtype="object")
    s = df[field].map(norm_text).astype("object")
    return s.where(s.map(lambda v: v.upper() not in UNKNOWN_TOKENS), "UNKNOWN")


def default_label_args(args: argparse.Namespace) -> argparse.Namespace:
    return argparse.Namespace(
        hard_collapse_mae=args.hard_collapse_mae, deep_collapse_mae=args.deep_collapse_mae,
        grind_mae_min=args.grind_mae_min, recover_mfe_min=args.recover_mfe_min, points_col=args.points_col,
    )


def parse_block_clauses(items: List[str]) -> List[Tuple[str, str]]:
    clauses = []
    for raw in items:
        if "=" not in str(raw):
            raise ValueError(f"--block must be metric=value, got: {raw}")
        m, v = str(raw).split("=", 1)
        clauses.append((m.strip(), norm_text(v.strip())))
    if not clauses:
        raise ValueError("At least one --block metric=value clause is required.")
    return clauses


def block_mask(df: pd.DataFrame, clauses: List[Tuple[str, str]]) -> pd.Series:
    mask = pd.Series(True, index=df.index)
    for metric, value in clauses:
        if metric not in df.columns:
            raise KeyError(f"Block metric not in dataset: {metric}")
        mask &= metric_values_zero_sum(df, metric).eq(value)
    return mask


# ---- distribution-free separation statistics (numpy only) -------------------
def _rankdata(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=float)
    order = np.argsort(a, kind="mergesort")
    ranks = np.empty(len(a), dtype=float)
    sa = a[order]
    i = 0
    while i < len(sa):
        j = i
        while j + 1 < len(sa) and sa[j + 1] == sa[i]:
            j += 1
        avg = (i + 1 + j + 1) / 2.0
        ranks[order[i:j + 1]] = avg
        i = j + 1
    return ranks


def auc_mannwhitney(loser: np.ndarray, winner: np.ndarray) -> float:
    """P(winner value > loser value). 0.5 = no separation; distance from 0.5 = strength."""
    n_l, n_w = len(loser), len(winner)
    if n_l == 0 or n_w == 0:
        return np.nan
    ranks = _rankdata(np.concatenate([loser, winner]))
    r_w = ranks[n_l:].sum()
    return float((r_w - n_w * (n_w + 1) / 2.0) / (n_l * n_w))


def ks_stat(loser: np.ndarray, winner: np.ndarray) -> float:
    if len(loser) == 0 or len(winner) == 0:
        return np.nan
    sl, sw = np.sort(loser), np.sort(winner)
    grid = np.sort(np.concatenate([sl, sw]))
    cdf_l = np.searchsorted(sl, grid, side="right") / len(sl)
    cdf_w = np.searchsorted(sw, grid, side="right") / len(sw)
    return float(np.max(np.abs(cdf_l - cdf_w)))


def cohens_d(loser: np.ndarray, winner: np.ndarray) -> float:
    n_l, n_w = len(loser), len(winner)
    if n_l < 2 or n_w < 2:
        return np.nan
    sl, sw = np.var(loser, ddof=1), np.var(winner, ddof=1)
    pooled = np.sqrt(((n_l - 1) * sl + (n_w - 1) * sw) / (n_l + n_w - 2))
    return float((np.mean(winner) - np.mean(loser)) / pooled) if pooled > 0 else np.nan


def candidate_features(df: pd.DataFrame, points_col: str, min_unique: int = 6) -> List[str]:
    feats = []
    for c in df.columns:
        lc = c.lower()
        if c in EXCLUDE_COLS or c == points_col:
            continue
        if any(s in lc for s in EXCLUDE_SUBSTR):
            continue
        col = pd.to_numeric(df[c], errors="coerce")
        if col.notna().sum() == 0:
            continue
        if col.dropna().nunique() < min_unique:  # effectively categorical
            continue
        feats.append(c)
    return feats


def build_poles(block: pd.DataFrame, args: argparse.Namespace) -> Tuple[pd.DataFrame, pd.DataFrame, Dict]:
    pts = pd.to_numeric(block["_pts"], errors="coerce")
    is_collapse = block["_label"].eq("COLLAPSE")
    losers = block[is_collapse & (pts <= args.loser_max_pts)].copy()
    if len(losers) < args.min_pole_n:  # fall back to all collapse if deep tail too thin
        losers = block[is_collapse].copy()
        loser_rule = "all COLLAPSE (deep tail < min_pole_n)"
    else:
        loser_rule = f"COLLAPSE & pts<={args.loser_max_pts}"
    winners = block[~is_collapse].copy()
    winners = winners.assign(_p=pd.to_numeric(winners["_pts"], errors="coerce")).sort_values("_p", ascending=False)
    if args.balance:
        winners = winners.head(len(losers))
        win_rule = f"NOT-COLLAPSE top-{len(losers)} by pts (balanced)"
    else:
        win_rule = "NOT-COLLAPSE (all)"
    meta = {"loser_rule": loser_rule, "winner_rule": win_rule,
            "loser_n": int(len(losers)), "winner_n": int(len(winners)),
            "loser_net": round2(pd.to_numeric(losers["_pts"], errors="coerce").sum()),
            "winner_net": round2(pd.to_numeric(winners["_pts"], errors="coerce").sum())}
    return losers, winners, meta


def rank_features(losers, winners, feats) -> List[Dict]:
    rows = []
    for f in feats:
        xl = pd.to_numeric(losers[f], errors="coerce").dropna().values
        xw = pd.to_numeric(winners[f], errors="coerce").dropna().values
        if len(xl) < 10 or len(xw) < 10:
            continue
        auc = auc_mannwhitney(xl, xw)
        rows.append({
            "feature": f, "n_loser": len(xl), "n_winner": len(xw),
            "mean_loser": round4(np.mean(xl)), "mean_winner": round4(np.mean(xw)),
            "median_loser": round4(np.median(xl)), "median_winner": round4(np.median(xw)),
            "cohens_d": round4(cohens_d(xl, xw)), "ks": round4(ks_stat(xl, xw)),
            "auc": round4(auc), "sep_strength": round4(abs(auc - 0.5) if pd.notna(auc) else np.nan),
        })
    rows.sort(key=lambda r: (-(r["sep_strength"] if pd.notna(r["sep_strength"]) else -1)))
    return rows


def fit_tree(losers, winners, feats, depth: int, min_leaf: int):
    try:
        from sklearn.tree import DecisionTreeClassifier, export_text
    except Exception:
        return None, "sklearn not installed - skipping interaction tree (pip install scikit-learn to enable)."
    Xl = losers[feats].apply(pd.to_numeric, errors="coerce")
    Xw = winners[feats].apply(pd.to_numeric, errors="coerce")
    X = pd.concat([Xl, Xw], ignore_index=True)
    med = X.median(numeric_only=True)
    X = X.fillna(med)
    y = np.array([1] * len(Xl) + [0] * len(Xw))  # 1 = loser
    clf = DecisionTreeClassifier(max_depth=depth, min_samples_leaf=min_leaf,
                                 class_weight="balanced", random_state=0)
    clf.fit(X.values, y)
    rules = export_text(clf, feature_names=list(feats), max_depth=depth)
    imp = sorted(zip(feats, clf.feature_importances_), key=lambda t: -t[1])
    imp = [(f, round4(v)) for f, v in imp if v > 0]
    # leaf purity: predicted loser-prob per training row -> summarize purest leaves
    leaf = clf.apply(X.values)
    dfp = pd.DataFrame({"leaf": leaf, "y": y})
    g = dfp.groupby("leaf")["y"].agg(["size", "mean"]).reset_index()
    g = g[g["size"] >= min_leaf].sort_values("mean", ascending=False)
    leaves = [{"leaf": int(r.leaf), "n": int(r["size"]), "loser_rate": round4(r["mean"])} for _, r in g.iterrows()]
    return {"rules": rules, "importances": imp, "leaves": leaves,
            "train_loser_rate": round4(y.mean())}, None


def session_concentration(losers, winners, session_col: str) -> Tuple[List[Dict], Dict]:
    if session_col not in losers.columns:
        return [], {"note": f"session column '{session_col}' absent"}
    lc = losers[session_col].astype(str).value_counts()
    wc = winners[session_col].astype(str).value_counts()
    sessions = sorted(set(lc.index) | set(wc.index))
    rows = []
    for s in sessions:
        ln, wn = int(lc.get(s, 0)), int(wc.get(s, 0))
        tot = ln + wn
        rows.append({"session": s, "loser_n": ln, "winner_n": wn,
                     "loser_share_of_session": round2(100.0 * ln / tot) if tot else np.nan})
    rows.sort(key=lambda r: -r["loser_n"])
    def hhi(counts):
        tot = counts.sum()
        return float(((counts / tot) ** 2).sum()) if tot else np.nan
    n_sess_total = len(sessions)
    top5_loser_share = round2(100.0 * lc.head(5).sum() / lc.sum()) if lc.sum() else np.nan
    summ = {
        "n_sessions_with_losers": int((lc > 0).sum()), "n_sessions_total": n_sess_total,
        "loser_HHI": round4(hhi(lc)), "winner_HHI": round4(hhi(wc)),
        "top5_sessions_loser_share_pct": top5_loser_share,
        "verdict": ("losers MORE concentrated than winners -> check session/time clustering"
                    if hhi(lc) > 1.4 * hhi(wc) else "loser/winner concentration similar -> not obviously session-clustered"),
    }
    return rows, summ


def run(args: argparse.Namespace) -> int:
    positions_path = Path(args.positions).expanduser().resolve()
    if not positions_path.exists():
        raise FileNotFoundError(positions_path)
    s21_path = Path(args.s21_script)
    if not s21_path.is_absolute():
        for c in [Path.cwd() / s21_path, positions_path.parent / s21_path, Path(__file__).resolve().parent / s21_path]:
            if c.exists():
                s21_path = c.resolve(); break
    s21 = load_s21_module(s21_path)
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else positions_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    df = pd.read_csv(positions_path, low_memory=False)
    df = s21.derive_research_buckets(df)
    exit_reason, exit_col = s21.get_exit_series(df)
    points, points_col = s21.get_points_series(df, args.points_col)
    label, detail, _ = s21.build_labels(df, default_label_args(args), exit_reason, points)
    df["_label"] = label.astype(str)
    df["_detail"] = detail.astype(str)
    df["_pts"] = pd.to_numeric(points, errors="coerce")

    clauses = parse_block_clauses(args.block)
    block = df[block_mask(df, clauses)].copy()
    if len(block) == 0:
        raise SystemExit(f"!! Block empty for {clauses}.")

    losers, winners, pole_meta = build_poles(block, args)
    if pole_meta["loser_n"] < args.min_pole_n or pole_meta["winner_n"] < args.min_pole_n:
        raise SystemExit(f"!! Pole too small: {pole_meta}. Loosen --loser-max-pts or --min-pole-n.")

    feats = candidate_features(block, points_col)
    log(f"Block {clauses} n={len(block)}")
    log(f"Poles: LOSER {pole_meta['loser_rule']} n={pole_meta['loser_n']} net={pole_meta['loser_net']} | "
        f"WINNER {pole_meta['winner_rule']} n={pole_meta['winner_n']} net={pole_meta['winner_net']}")
    log(f"Candidate raw continuous features: {len(feats)}")
    if len(feats) < 3:
        log("!! Very few numeric features discovered - check the enriched file's raw columns.")

    feat_rows = rank_features(losers, winners, feats)
    tree, tree_msg = fit_tree(losers, winners, feats, args.tree_depth, args.tree_min_leaf)
    sess_rows, sess_summ = session_concentration(losers, winners, args.session_col)

    prefix = args.prefix or DEFAULT_PREFIX
    fpath = out_dir / f"{prefix}_FEATURE_SEPARATION.csv"
    spath = out_dir / f"{prefix}_SESSION_CONCENTRATION.csv"
    tpath = out_dir / f"{prefix}_TREE_RULES.txt"
    mpath = out_dir / f"{prefix}_META.json"
    pd.DataFrame(feat_rows).to_csv(fpath, index=False, quoting=csv.QUOTE_MINIMAL)
    pd.DataFrame(sess_rows).to_csv(spath, index=False, quoting=csv.QUOTE_MINIMAL)
    with tpath.open("w", encoding="utf-8") as fh:
        if tree:
            fh.write("LOSER = 1, WINNER = 0  (class_weight balanced)\n")
            fh.write(f"train_loser_rate={tree['train_loser_rate']}\n\nIMPORTANCES (interaction view):\n")
            for f, v in tree["importances"]:
                fh.write(f"  {v:<8} {f}\n")
            fh.write("\nPUREST LEAVES (loser_rate desc):\n")
            for lf in tree["leaves"][:12]:
                fh.write(f"  leaf {lf['leaf']:<4} n={lf['n']:<5} loser_rate={lf['loser_rate']}\n")
            fh.write("\nRULES:\n" + tree["rules"])
        else:
            fh.write(tree_msg or "tree unavailable")

    meta = {"positions_file": str(positions_path), "positions_sha256": sha256_file(positions_path),
            "block_clauses": [f"{m}={v}" for m, v in clauses], "block_n": int(len(block)),
            "points_column": points_col, "exit_reason_column": exit_col, "session_column": args.session_col,
            "poles": pole_meta, "n_features_ranked": len(feat_rows),
            "tree_available": bool(tree), "session": sess_summ}
    mpath.write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")

    log("\nTop raw-continuous separators (|AUC-0.5| desc):")
    for r in feat_rows[:10]:
        log(f"  auc={r['auc']:<6} sep={r['sep_strength']:<6} ks={r['ks']:<6} d={r['cohens_d']:<7} "
            f"L={r['mean_loser']:<8} W={r['mean_winner']:<8} {r['feature']}")
    if tree:
        log("\nTree importances (combination signal):")
        for f, v in tree["importances"][:6]:
            log(f"  {v:<8} {f}")
        if tree["leaves"]:
            top = tree["leaves"][0]
            log(f"Purest leaf: n={top['n']} loser_rate={top['loser_rate']} (vs base {tree['train_loser_rate']})")
    else:
        log("\n" + (tree_msg or ""))
    log(f"\nSession: {sess_summ.get('verdict','')} | loserHHI={sess_summ.get('loser_HHI')} winnerHHI={sess_summ.get('winner_HHI')}")
    log(f"\nFiles: {fpath.name} | {spath.name} | {tpath.name} | {mpath.name}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="S24 within-block P&L-pole separation scanner")
    ap.add_argument("--positions", required=True)
    ap.add_argument("--block", action="append", default=["entry_atr_bucket=ATR_HIGH_0.50_0.80"],
                    help="Conditioning clause metric=value (repeatable, AND).")
    ap.add_argument("--loser-max-pts", type=float, default=-7.0,
                    help="Loser pole = COLLAPSE with realized pts <= this (deep-loss tail). Default -7.")
    ap.add_argument("--balance", action="store_true", default=True,
                    help="Balance winner pole to loser count (top-N winners by pts). Default on.")
    ap.add_argument("--no-balance", dest="balance", action="store_false")
    ap.add_argument("--min-pole-n", type=int, default=20)
    ap.add_argument("--tree-depth", type=int, default=3)
    ap.add_argument("--tree-min-leaf", type=int, default=20)
    ap.add_argument("--session-col", default="source_file")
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
