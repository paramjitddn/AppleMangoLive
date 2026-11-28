#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Patch_PositionExcursionEnricher_FavorableVelocity_RawEnricherName.py
====================================================================

One-time patcher for:

    PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py

Changes made in-place:
1. Adds favorable/upside velocity telemetry to Phase E AFM fields.
2. Changes default enriched output name to RawEnricher.csv.
3. Skips RawEnricher.csv when scanning raw CSV files, so the enricher does not
   accidentally read its own output as a raw price file.

Run from the folder containing PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py:

    py .\Patch_PositionExcursionEnricher_FavorableVelocity_RawEnricherName.py

Optional:

    py .\Patch_PositionExcursionEnricher_FavorableVelocity_RawEnricherName.py --script ".\PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py"

The patcher creates a backup beside the script:
    PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py.bak_pre_fav_velocity
"""

from __future__ import annotations

import argparse
from pathlib import Path


FAVORABLE_CONSTANT_BLOCK = """AFM_FAVORABLE_VELOCITY_WINDOWS = ((0, 5), (0, 10), (0, 15), (5, 15), (10, 20))
"""

EMPTY_FIELDS_INSERT = """    for start, end in AFM_FAVORABLE_VELOCITY_WINDOWS:
        out[f"favorable_velocity_{int(start)}_{int(end)}"] = np.nan
        out[f"mfe_velocity_{int(start)}_{int(end)}"] = np.nan
    for win in AFM_MAX_VELOCITY_WINDOWS:
        out[f"max_favorable_velocity_{int(win)}s"] = np.nan
        out[f"max_mfe_velocity_{int(win)}s"] = np.nan
    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        out[f"favorable_velocity_to_first_mfe_ge_{suf}"] = np.nan
        out[f"mfe_velocity_to_first_mfe_ge_{suf}"] = np.nan
    out["favorable_accel_0_5_to_5_15"] = np.nan
    out["mfe_accel_0_5_to_5_15"] = np.nan
"""

COMPUTE_FIELDS_INSERT = """    # Favorable/upside velocity telemetry.
    #
    # These are path-derived and independent of exit reason. They let S20 split
    # fast TP2 continuation from strong-upside flip/reversal without using TP2
    # as the direct target.
    #
    # favorable_velocity_* uses current_points change over a fixed window.
    # mfe_velocity_* uses cumulative MFE expansion over the same window.
    for start, end in AFM_FAVORABLE_VELOCITY_WINDOWS:
        p_start = _series_value_at_or_before(seconds, current_points, float(start))
        p_end = _series_value_at_or_before(seconds, current_points, float(end))
        if pd.notna(p_start) and pd.notna(p_end) and float(end) > float(start):
            out[f"favorable_velocity_{int(start)}_{int(end)}"] = round(max(float(p_end) - float(p_start), 0.0) / (float(end) - float(start)), 6)

        mfe_start = _series_value_at_or_before(seconds, cum_mfe, float(start))
        mfe_end = _series_value_at_or_before(seconds, cum_mfe, float(end))
        if pd.notna(mfe_start) and pd.notna(mfe_end) and float(end) > float(start):
            out[f"mfe_velocity_{int(start)}_{int(end)}"] = round(max(float(mfe_end) - float(mfe_start), 0.0) / (float(end) - float(start)), 6)

    # Maximum favorable burst over rolling raw-path windows.
    # Uses the best positive current_points expansion inside each window, not
    # exit outcome. This captures fast continuation even when the trade later
    # gives back.
    pts_arr = current_points.to_numpy(dtype=float)
    mfe_arr = cum_mfe.to_numpy(dtype=float)
    for win in AFM_MAX_VELOCITY_WINDOWS:
        best_fav = np.nan
        best_mfe = np.nan
        for i in range(len(sec_arr)):
            j = np.searchsorted(sec_arr, sec_arr[i] + float(win), side="right") - 1
            if j <= i:
                continue

            segment_points = pts_arr[i + 1 : j + 1]
            if len(segment_points):
                best_point = np.nanmax(segment_points)
                if np.isfinite(best_point):
                    dt_idx = i + 1 + int(np.nanargmax(segment_points))
                    dt = sec_arr[dt_idx] - sec_arr[i]
                    if dt > 0:
                        vel = max(float(best_point) - float(pts_arr[i]), 0.0) / float(dt)
                        if pd.isna(best_fav) or vel > best_fav:
                            best_fav = vel

            segment_mfe = mfe_arr[i + 1 : j + 1]
            if len(segment_mfe):
                best_mfe_point = np.nanmax(segment_mfe)
                if np.isfinite(best_mfe_point):
                    dt_idx = i + 1 + int(np.nanargmax(segment_mfe))
                    dt = sec_arr[dt_idx] - sec_arr[i]
                    if dt > 0:
                        vel = max(float(best_mfe_point) - float(mfe_arr[i]), 0.0) / float(dt)
                        if pd.isna(best_mfe) or vel > best_mfe:
                            best_mfe = vel

        out[f"max_favorable_velocity_{int(win)}s"] = round(float(best_fav), 6) if pd.notna(best_fav) else np.nan
        out[f"max_mfe_velocity_{int(win)}s"] = round(float(best_mfe), 6) if pd.notna(best_mfe) else np.nan

    # Threshold-to-first-MFE implied speeds. These are not a replacement for
    # rolling max favorable velocity, but are useful for fast-TP2 continuation
    # screening when the path has sparse ticks.
    for thr in AFM_FAVORABLE_THRESHOLDS:
        suf = _points_suffix(thr)
        tsec = first_mfe_times.get(float(thr))
        if tsec is not None and pd.notna(tsec) and float(tsec) > 0:
            out[f"favorable_velocity_to_first_mfe_ge_{suf}"] = round(float(thr) / float(tsec), 6)
            out[f"mfe_velocity_to_first_mfe_ge_{suf}"] = round(float(thr) / float(tsec), 6)

    fav_0_5 = safe_float(out.get("favorable_velocity_0_5"), np.nan)
    fav_5_15 = safe_float(out.get("favorable_velocity_5_15"), np.nan)
    if pd.notna(fav_0_5) and pd.notna(fav_5_15):
        out["favorable_accel_0_5_to_5_15"] = round(float(fav_5_15) - float(fav_0_5), 6)

    mfe_0_5 = safe_float(out.get("mfe_velocity_0_5"), np.nan)
    mfe_5_15 = safe_float(out.get("mfe_velocity_5_15"), np.nan)
    if pd.notna(mfe_0_5) and pd.notna(mfe_5_15):
        out["mfe_accel_0_5_to_5_15"] = round(float(mfe_5_15) - float(mfe_0_5), 6)

"""


def replace_once(text: str, old: str, new: str) -> tuple[str, bool]:
    if old not in text:
        return text, False
    return text.replace(old, new, 1), True


def patch_script(path: Path) -> dict:
    original = path.read_text(encoding="utf-8")
    text = original
    changes = []

    # 1) Add AFM_FAVORABLE_VELOCITY_WINDOWS constant.
    if "AFM_FAVORABLE_VELOCITY_WINDOWS" not in text:
        old = "AFM_MAX_VELOCITY_WINDOWS = (5, 10)\n"
        new = old + FAVORABLE_CONSTANT_BLOCK
        text, ok = replace_once(text, old, new)
        if not ok:
            raise RuntimeError("Could not find AFM_MAX_VELOCITY_WINDOWS = (5, 10)")
        changes.append("added AFM_FAVORABLE_VELOCITY_WINDOWS")

    # 2) Add blank columns to empty_afm_event_fields after max adverse velocity blanks.
    if "max_favorable_velocity_5s" not in text:
        old = """    for win in AFM_MAX_VELOCITY_WINDOWS:
        out[f"max_adverse_velocity_{int(win)}s"] = np.nan
"""
        new = old + EMPTY_FIELDS_INSERT
        text, ok = replace_once(text, old, new)
        if not ok:
            raise RuntimeError("Could not find max_adverse_velocity blank-field block in empty_afm_event_fields")
        changes.append("added favorable velocity blank schema fields")

    # 3) Add compute logic after max adverse velocity compute block.
    if "Favorable/upside velocity telemetry." not in text:
        anchor = """    for thr in AFM_RECOVERY_THRESHOLDS:
"""
        idx = text.find(anchor)
        if idx < 0:
            raise RuntimeError("Could not find AFM_RECOVERY_THRESHOLDS loop anchor")
        text = text[:idx] + COMPUTE_FIELDS_INSERT + text[idx:]
        changes.append("added favorable velocity compute logic")

    # 4) Change default output-name help.
    text, ok = replace_once(
        text,
        'ap.add_argument("--output-name", default=None, help="Output CSV name. Default: <positions_stem>_MAE_MFE.csv")',
        'ap.add_argument("--output-name", default=None, help="Output CSV name. Default: RawEnricher.csv")',
    )
    if ok:
        changes.append("changed --output-name help default")

    # 5) Change default output name.
    text, ok = replace_once(
        text,
        'output_name = args.output_name or f"{positions_path.stem}_MAE_MFE.csv"',
        'output_name = args.output_name or "RawEnricher.csv"',
    )
    if ok:
        changes.append("changed default output filename to RawEnricher.csv")
    elif 'output_name = args.output_name or "RawEnricher.csv"' not in text:
        raise RuntimeError("Could not find output_name assignment")

    # 6) Avoid reading RawEnricher.csv as a raw input file.
    raw_skip_old = 'if lower in {positions_path.name.lower(), "raw_price_file_audit.csv", "position_excursion_enrichment_audit.csv"}:'
    raw_skip_new = 'if lower in {positions_path.name.lower(), "rawenricher.csv", "raw_price_file_audit.csv", "position_excursion_enrichment_audit.csv"}:'
    text, ok = replace_once(text, raw_skip_old, raw_skip_new)
    if ok:
        changes.append("added RawEnricher.csv to raw-file skip list")

    if text == original:
        return {"changed": False, "changes": [], "backup": ""}

    backup = path.with_suffix(path.suffix + ".bak_pre_fav_velocity")
    if not backup.exists():
        backup.write_text(original, encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    return {"changed": True, "changes": changes, "backup": str(backup)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", default="PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py")
    args = ap.parse_args()

    path = Path(args.script).expanduser().resolve()
    if not path.exists():
        raise SystemExit(f"[HARD STOP] script not found: {path}")

    result = patch_script(path)
    print(f"Script: {path}")
    if not result["changed"]:
        print("No changes made; script already appears patched.")
        return 0

    print(f"Backup: {result['backup']}")
    print("Applied changes:")
    for c in result["changes"]:
        print(f"  - {c}")
    print("")
    print("Next run will default to:")
    print("  RawEnricher.csv")
    print("")
    print("New favorable/upside velocity columns include:")
    for c in [
        "favorable_velocity_0_5",
        "favorable_velocity_0_10",
        "favorable_velocity_0_15",
        "max_favorable_velocity_5s",
        "max_favorable_velocity_10s",
        "mfe_velocity_0_10",
        "max_mfe_velocity_5s",
        "favorable_velocity_to_first_mfe_ge_2",
        "favorable_accel_0_5_to_5_15",
    ]:
        print(f"  - {c}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
