from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


FOLDER = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1")
POSITIONS_PATH = Path(__file__).resolve().parent / "parent1_analysis" / "positions.csv"
OUT = Path(__file__).resolve().parent / "parent1_analysis" / "added_points_analysis.json"


positions = pd.read_csv(POSITIONS_PATH)
positions["entry_time"] = pd.to_datetime(positions.entry_time, errors="coerce")
positions["exit_time"] = pd.to_datetime(positions.exit_time, errors="coerce")
positions["duration_seconds"] = (positions.exit_time - positions.entry_time).dt.total_seconds()

books = sorted(FOLDER.glob("*.xlsx"), key=lambda p: (p.stat().st_mtime, p.name.lower()))
initial_books = {p.name for p in books[:61]}
added_books = {p.name for p in books[61:]}
positions["sample"] = np.where(positions.source_file.isin(initial_books), "initial_61", "added_39")


def point_summary(df: pd.DataFrame) -> dict:
    wins = float(df.loc[df.gross_points > 0, "gross_points"].sum())
    losses = float(df.loc[df.gross_points < 0, "gross_points"].sum())
    return {
        "n": int(len(df)),
        "point_sum": float(df.gross_points.sum()),
        "winner_points": wins,
        "loss_points": losses,
        "point_pf": wins / abs(losses) if losses else None,
        "mean_points": float(df.gross_points.mean()),
        "median_points": float(df.gross_points.median()),
        "win_rate": float((df.gross_points > 0).mean()),
        "large_loss_n": int(df.large_loss.astype(bool).sum()),
        "large_loss_pct": float(df.large_loss.astype(bool).mean()),
        "standalone_bsl_n": int(df.standalone_bsl.astype(bool).sum()),
        "standalone_bsl_pct": float(df.standalone_bsl.astype(bool).mean()),
        "median_duration_seconds": float(df.duration_seconds.median()),
        "mean_duration_seconds": float(df.duration_seconds.mean()),
        "p90_duration_seconds": float(df.duration_seconds.quantile(.9)),
    }


def grouped(df: pd.DataFrame, by: str) -> list[dict]:
    return [{by: str(k), **point_summary(g)} for k, g in df.groupby(by, dropna=False)]


paths = []
for path, group in positions.groupby("exit_path", dropna=False):
    paths.append({"exit_path": str(path), **point_summary(group)})

tp1_mask = positions.has_tp1.astype(bool)
pre_tp1 = positions[~tp1_mask]
post_tp1 = positions[tp1_mask]
ratchet_bsl = positions[positions.exit_path.eq("TP1→BSL")]

requested = pd.to_numeric(positions.d_requested_lots, errors="coerce")
executed = pd.to_numeric(positions.lots, errors="coerce")
reduced = executed < requested

# Re-entry cadence by workbook.
cadence_parts = []
for source_file, group in positions.groupby("source_file"):
    group = group.sort_values(["entry_time", "exit_time"]).copy()
    group["idle_seconds"] = (group.entry_time - group.exit_time.shift(1)).dt.total_seconds()
    cadence_parts.append(group[["source_file", "sample", "idle_seconds"]])
cadence = pd.concat(cadence_parts, ignore_index=True)


def cadence_summary(df: pd.DataFrame) -> dict:
    gaps = df.idle_seconds.dropna()
    return {
        "repeat_n": int(len(gaps)),
        "median_idle_seconds": float(gaps.median()),
        "p25_idle_seconds": float(gaps.quantile(.25)),
        "p75_idle_seconds": float(gaps.quantile(.75)),
        "within_20_seconds": int(gaps.le(20).sum()),
        "within_70_seconds": int(gaps.le(70).sum()),
    }


# Selected descriptive entry slices, evaluated in points and by month.
slice_masks = {
    "green_ticks_6": pd.to_numeric(positions.d_green_ticks, errors="coerce").eq(6),
    "ema_0.225_0.300": pd.to_numeric(positions.d_entry_ema_gap_signed, errors="coerce").between(.225, .3, inclusive="left"),
    "ema_0.300_0.375": pd.to_numeric(positions.d_entry_ema_gap_signed, errors="coerce").between(.3, .375, inclusive="left"),
    "ema_gap_slope_ge_0.10": pd.to_numeric(positions.d_ema_gap_slope_points, errors="coerce").ge(.10),
    "momentum_quality_60_70": pd.to_numeric(positions.a_momentum_quality, errors="coerce").between(60, 70, inclusive="left"),
    "spacing_ge_600": pd.to_numeric(positions.d_seconds_since_last_entry, errors="coerce").ge(600),
}
slices = {}
for name, mask in slice_masks.items():
    frame = positions[mask.fillna(False)]
    slices[name] = {
        "overall": point_summary(frame),
        "monthly": grouped(frame.assign(month=frame.entry_time.dt.strftime("%Y-%m")), "month"),
    }

result = {
    "manifest": {
        "workbooks": len(books),
        "initial_workbooks": len(initial_books),
        "added_workbooks": len(added_books),
        "first_added": books[61].name,
        "last_added": books[-1].name,
    },
    "sample": grouped(positions, "sample"),
    "monthly": grouped(positions.assign(month=positions.entry_time.dt.strftime("%Y-%m")), "month"),
    "exit_paths": sorted(paths, key=lambda x: x["point_sum"]),
    "pre_tp1": point_summary(pre_tp1),
    "post_tp1": point_summary(post_tp1),
    "tp1_to_bsl": point_summary(ratchet_bsl),
    "tp1_to_bsl_negative_n": int((ratchet_bsl.gross_points < 0).sum()),
    "tp1_to_bsl_large_loss_n": int((ratchet_bsl.gross_points <= -5).sum()),
    "large_loss_exit_paths": positions[positions.large_loss.astype(bool)].exit_path.value_counts().to_dict(),
    "precursor_sizing": {
        "reduced_n": int(reduced.sum()),
        "reduced_pct": float(reduced.mean()),
        "unchanged_n": int((executed == requested).sum()),
        "requested_mean_lots": float(requested.mean()),
        "executed_mean_lots": float(executed.mean()),
        "reduced_point_summary": point_summary(positions[reduced]),
        "unchanged_point_summary": point_summary(positions[~reduced]),
    },
    "cadence": {k: cadence_summary(g) for k, g in cadence.groupby("sample")},
    "selected_slices": slices,
}

OUT.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
print(json.dumps(result, indent=2, default=str))
