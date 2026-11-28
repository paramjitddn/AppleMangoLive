#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Repair_PositionExcursionEnricher_FavorableVelocityPatch.py
==========================================================

Repairs the favorable-velocity patch if the compute block was accidentally
inserted into empty_afm_event_fields().

Symptom fixed:
    NameError: name 'seconds' is not defined
    inside empty_afm_event_fields()

Run from the folder containing:
    PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py

Command:
    py .\Repair_PositionExcursionEnricher_FavorableVelocityPatch.py

Optional:
    py .\Repair_PositionExcursionEnricher_FavorableVelocityPatch.py --script ".\PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py"

Creates backup:
    PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py.bak_repair_fav_velocity
"""

from __future__ import annotations

import argparse
from pathlib import Path


COMPUTE_BLOCK = """    # Favorable/upside velocity telemetry.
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


def find_func_range(text: str, name: str) -> tuple[int, int]:
    start = text.find(f"def {name}(")
    if start < 0:
        raise RuntimeError(f"Could not find function: {name}")
    next_def = text.find("\ndef ", start + 1)
    if next_def < 0:
        next_def = len(text)
    return start, next_def


def remove_compute_block_from_empty_function(text: str) -> tuple[str, bool]:
    s, e = find_func_range(text, "empty_afm_event_fields")
    body = text[s:e]
    marker = "    # Favorable/upside velocity telemetry."
    m = body.find(marker)
    if m < 0:
        return text, False

    # Remove from marker through the AFM_FAVORABLE_THRESHOLDS threshold-speed block
    # and the acceleration block, ending just before the next existing recovery blanks.
    after_marker = body.find("    for thr in AFM_RECOVERY_THRESHOLDS:", m)
    if after_marker < 0:
        raise RuntimeError("Found misplaced favorable block but could not locate following AFM_RECOVERY_THRESHOLDS in empty_afm_event_fields")

    new_body = body[:m] + body[after_marker:]
    return text[:s] + new_body + text[e:], True


def insert_compute_block_into_compute_function(text: str) -> tuple[str, bool]:
    s, e = find_func_range(text, "compute_afm_event_fields")
    body = text[s:e]

    # Already present in compute function.
    if "Favorable/upside velocity telemetry." in body:
        return text, False

    anchor = "    for thr in AFM_RECOVERY_THRESHOLDS:\n"
    idx = body.find(anchor)
    if idx < 0:
        raise RuntimeError("Could not find AFM_RECOVERY_THRESHOLDS anchor inside compute_afm_event_fields")

    new_body = body[:idx] + COMPUTE_BLOCK + body[idx:]
    return text[:s] + new_body + text[e:], True


def ensure_rawenricher_default(text: str) -> tuple[str, list[str]]:
    changes = []

    old = 'ap.add_argument("--output-name", default=None, help="Output CSV name. Default: <positions_stem>_MAE_MFE.csv")'
    new = 'ap.add_argument("--output-name", default=None, help="Output CSV name. Default: RawEnricher.csv")'
    if old in text:
        text = text.replace(old, new, 1)
        changes.append("fixed --output-name help")

    old = 'output_name = args.output_name or f"{positions_path.stem}_MAE_MFE.csv"'
    new = 'output_name = args.output_name or "RawEnricher.csv"'
    if old in text:
        text = text.replace(old, new, 1)
        changes.append("fixed default output_name")

    old = 'if lower in {positions_path.name.lower(), "raw_price_file_audit.csv", "position_excursion_enrichment_audit.csv"}:'
    new = 'if lower in {positions_path.name.lower(), "rawenricher.csv", "raw_price_file_audit.csv", "position_excursion_enrichment_audit.csv"}:'
    if old in text:
        text = text.replace(old, new, 1)
        changes.append("added RawEnricher.csv raw-scan skip")

    return text, changes


def patch(path: Path) -> dict:
    original = path.read_text(encoding="utf-8")
    text = original
    changes = []

    text, removed = remove_compute_block_from_empty_function(text)
    if removed:
        changes.append("removed misplaced favorable-velocity compute block from empty_afm_event_fields")

    text, inserted = insert_compute_block_into_compute_function(text)
    if inserted:
        changes.append("inserted favorable-velocity compute block into compute_afm_event_fields")

    text, more = ensure_rawenricher_default(text)
    changes.extend(more)

    if text == original:
        return {"changed": False, "changes": [], "backup": ""}

    backup = path.with_suffix(path.suffix + ".bak_repair_fav_velocity")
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

    result = patch(path)
    print(f"Script: {path}")
    if not result["changed"]:
        print("No changes made; script already appears repaired.")
        return 0

    print(f"Backup: {result['backup']}")
    print("Applied repair changes:")
    for c in result["changes"]:
        print(f"  - {c}")

    print("")
    print("Now rerun:")
    print('  py .\\PositionExcursionEnricher_RAW_PRICE_PHASEE_AFM_NORMALIZED.py --positions ".\\slice_explorer_positions.csv"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
